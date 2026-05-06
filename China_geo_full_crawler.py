"""
china_geo_full_crawler.py
─────────────────────────────────────────────────────────────────────────────
全国行政区划 GeoJSON / 坐标数据全量爬取 + 省市区名称映射表生成工具

数据来源：阿里云 DataV 地理数据服务 v3
    {code}.json       → 该区划自身边界多边形
    {code}_full.json  → 该区划 + 所有直属子区划边界（县级无此版本）

爬取策略（自顶向下三级展开，由接口数据驱动，无需预置代码表）：
    全国(100000)
        └─ 省/直辖市/自治区(34) ← 100000_full.json 解析
            └─ 地级市           ← {province}_full.json 解析
                └─ 县/区        ← {city}_full.json 解析

输出目录结构：
    output/
    ├── geojson/            原始 GeoJSON（自身轮廓）
    │   ├── 100000.json
    │   ├── province/
    │   ├── city/
    │   └── county/
    ├── geojson_full/       原始 GeoJSON（含子区域）
    │   ├── 100000_full.json
    │   ├── province/
    │   └── city/
    ├── coords/             各区划坐标点 CSV
    │   ├── national/
    │   ├── province/
    │   ├── city/
    │   └── county/
    └── mapping/            ★ 名称→编码映射表（三种格式）
        ├── region_map.json     完整层级嵌套结构（便于程序查询）
        ├── region_flat.csv     扁平表（便于导入数据库 / Excel 查阅）
        └── region_search.json  名称反查索引（支持全名/短名模糊检索）

依赖：pip install requests tqdm
"""

from __future__ import annotations

import csv
import json
import logging
import math
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import requests
from geo_distance import haversine_distance
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:
    from tqdm import tqdm
    HAS_TQDM = True
except ImportError:
    HAS_TQDM = False

# ─────────────────────────────────────────────────────────────────────────────
# 常量 & 类型
# ─────────────────────────────────────────────────────────────────────────────

BASE_URL = "https://geo.datav.aliyun.com/areas_v3/bound"

Level = Literal["national", "province", "city", "county"]

LEVEL_SUBDIR: dict[str, str] = {
    "national": "national",
    "province": "province",
    "city":     "city",
    "county":   "county",
}

REQUEST_HEADERS = {
    "Accept":     "application/json, text/javascript, */*; q=0.01",
    "Origin":     "https://datav.aliyun.com",
    "Referer":    "https://datav.aliyun.com/tools/atlas/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
}

# ─────────────────────────────────────────────────────────────────────────────
# 日志
# ─────────────────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("../crawler.log", mode="a", encoding="utf-8"),
    ],
)
log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# 映射表数据结构
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class RegionNode:
    """
    单个行政区划节点。

    Attributes:
        adcode:      六位区划代码，如 "330106"
        name:        区划名称，如 "西湖区"
        level:       行政级别 national / province / city / county
        center:      接口提供的中心点 [经度, 纬度]（可能为 None）
        centroid:    接口提供的重心点 [经度, 纬度]（可能为 None）
        parent_code: 父级区划代码（全国级为 None）
        children:    直属子区划列表（叶节点为空列表）
    """
    adcode:      str
    name:        str
    level:       str
    center:      list[float] | None   = None
    centroid:    list[float] | None   = None
    parent_code: str | None           = None
    children:    list["RegionNode"]   = field(default_factory=list)

    def to_dict(self) -> dict:
        """递归序列化（含所有子节点）。"""
        return {
            "adcode":      self.adcode,
            "name":        self.name,
            "level":       self.level,
            "center":      self.center,
            "centroid":    self.centroid,
            "parent_code": self.parent_code,
            "children":    [c.to_dict() for c in self.children],
        }


class RegionMapping:
    """
    省市区名称 ↔ 行政编码双向映射表，爬取过程中实时构建。

    查询接口
    ─────────────────────────────────────────────────────────
    mapping["330100"]                         按 adcode 取节点
    mapping.name_to_codes("杭州市")           名称精确查 adcode 列表
    mapping.search("杭州")                    关键字模糊查节点列表
    mapping.resolve("浙江省","杭州市","西湖区") 省市区三级联查
    ─────────────────────────────────────────────────────────
    """

    def __init__(self) -> None:
        self._nodes: dict[str, RegionNode]   = {}
        # 名称索引：name → [adcode, ...]（同名不同省的区划会有多个）
        self._name_index: dict[str, list[str]] = defaultdict(list)
        self._root: RegionNode | None          = None

    # ── 写入 ────────────────────────────────────────────────────────────

    def add(self, node: RegionNode) -> None:
        """注册节点，同时建立全名和短名两条索引。"""
        if node.adcode in self._nodes:
            return  # 已注册，幂等跳过
        self._nodes[node.adcode] = node
        for name in {node.name, _strip_suffix(node.name)}:
            if node.adcode not in self._name_index[name]:
                self._name_index[name].append(node.adcode)
        if node.adcode == "100000":
            self._root = node

    def link(self, child_code: str, parent_code: str) -> None:
        """建立父子关系。"""
        parent = self._nodes.get(parent_code)
        child  = self._nodes.get(child_code)
        if not parent or not child:
            return
        if child not in parent.children:
            parent.children.append(child)
        child.parent_code = parent_code

    # ── 查询 ────────────────────────────────────────────────────────────

    def __getitem__(self, adcode: str) -> RegionNode | None:
        return self._nodes.get(adcode)

    def __len__(self) -> int:
        return len(self._nodes)

    def name_to_codes(self, name: str) -> list[str]:
        """
        按名称精确查找 adcode 列表。
        支持全名（"杭州市"）和短名（"杭州"）。
        同名区划（如多个省都有"新城区"）会返回多个 adcode。
        """
        return list(self._name_index.get(name, []))

    def search(self, keyword: str) -> list[RegionNode]:
        """
        关键字模糊搜索，返回所有名称包含 keyword 的节点。

        示例：search("开发区") 可匹配全国所有带"开发区"的区划。
        """
        seen:   set[str]        = set()
        result: list[RegionNode] = []
        for name, codes in self._name_index.items():
            if keyword in name:
                for code in codes:
                    if code not in seen:
                        node = self._nodes.get(code)
                        if node:
                            result.append(node)
                            seen.add(code)
        return result

    def resolve(
        self,
        province: str,
        city:     str | None = None,
        county:   str | None = None,
    ) -> RegionNode | None:
        """
        省市区三级联查，逐层缩小范围，返回最精确匹配的节点。

        Args:
            province: 省级名称，支持全名/短名，如 "浙江省" 或 "浙江"
            city:     市级名称；None 时返回省级节点
            county:   县区名称；None 时返回市级节点

        Returns:
            匹配到的最深层 RegionNode，任意一级未匹配则返回 None

        用法：
            node = mapping.resolve("浙江省", "杭州市", "西湖区")
            node = mapping.resolve("北京市")           # 只查省级
            node = mapping.resolve("广东省", "广州市") # 查到市级
        """
        prov_node = self._find_in_level(province, "province")
        if prov_node is None:
            return None
        if city is None:
            return prov_node

        city_node = self._find_child(prov_node, city, "city")
        if city_node is None:
            return None
        if county is None:
            return city_node

        return self._find_child(city_node, county, "county")

    def _find_in_level(self, name: str, level: str) -> RegionNode | None:
        """在指定级别中按全名/短名查找节点。"""
        for n in (name, _strip_suffix(name)):
            for code in self._name_index.get(n, []):
                node = self._nodes.get(code)
                if node and node.level == level:
                    return node
        return None

    def _find_child(self, parent: RegionNode, name: str, level: str) -> RegionNode | None:
        """在 parent 的直属子节点中按名称查找。"""
        candidates = {name, _strip_suffix(name)}
        for child in parent.children:
            if child.level == level and (
                child.name in candidates
                or _strip_suffix(child.name) in candidates
            ):
                return child
        return None

    def _find_descendant(self, parent: RegionNode, name: str, level: str) -> RegionNode | None:
        """在 parent 的所有后代节点中按名称查找指定级别的节点。"""
        candidates = {name, _strip_suffix(name)}
        for child in parent.children:
            if child.level == level and (
                child.name in candidates
                or _strip_suffix(child.name) in candidates
            ):
                return child
            found = self._find_descendant(child, name, level)
            if found:
                return found
        return None

    def resolve_place(self, path: str) -> RegionNode | None:
        """按省-市-县字符串解析出最精确的 RegionNode。"""
        parts = [part.strip() for part in path.split("-") if part.strip()]
        if not parts:
            return None

        if len(parts) == 1:
            # 尝试省/市/县任一级精确匹配
            return self._find_in_level(parts[0], "province") or \
                   self._find_in_level(parts[0], "city") or \
                   self._find_in_level(parts[0], "county")

        province = parts[0]
        prov_node = self._find_in_level(province, "province")
        if prov_node is None:
            return None

        if len(parts) == 2:
            second = parts[1]
            return (
                self._find_child(prov_node, second, "city")
                or self._find_descendant(prov_node, second, "county")
            )

        if len(parts) >= 3:
            city = parts[1]
            county = parts[2]
            city_node = self._find_child(prov_node, city, "city")
            if city_node:
                return self._find_child(city_node, county, "county")
            # 兼容直辖市省-区格式
            if prov_node.name == city or _strip_suffix(prov_node.name) == _strip_suffix(city):
                return self._find_descendant(prov_node, county, "county")
            return None

        return None

    def distance_between(
        self,
        place_a: str,
        place_b: str,
        use: str = "center",
    ) -> float | None:
        """返回两个地点中心点之间的公里距离。"""
        node_a = self.resolve_place(place_a)
        node_b = self.resolve_place(place_b)
        if not node_a or not node_b:
            return None

        coord_a = getattr(node_a, use, None) or node_a.centroid
        coord_b = getattr(node_b, use, None) or node_b.centroid
        if not coord_a or not coord_b:
            return None

        return haversine_distance(coord_a, coord_b)

    # ── 导出 ────────────────────────────────────────────────────────────

    def to_nested_dict(self) -> dict:
        """
        导出完整层级嵌套 JSON 结构，格式：

            {
              "adcode": "100000", "name": "中国",
              "children": [
                {
                  "adcode": "110000", "name": "北京市",
                  "center": [116.405285, 39.904989],
                  "children": [
                    { "adcode": "110100", "name": "市辖区", ... }
                  ]
                }, ...
              ]
            }
        """
        return self._root.to_dict() if self._root else {}

    def to_flat_records(self) -> list[dict]:
        """
        导出扁平记录列表，便于写入 CSV 或数据库。

        每条记录字段：
            adcode        六位区划代码
            name          区划名称
            level         行政级别
            parent_code   父级代码
            parent_name   父级名称
            province_code 所属省级代码
            province_name 所属省级名称
            city_code     所属市级代码（省/国家级为空）
            city_name     所属市级名称
            center_lng    中心点经度
            center_lat    中心点纬度
            centroid_lng  重心点经度
            centroid_lat  重心点纬度
        """
        records = []
        for node in self._nodes.values():
            parent       = self._nodes.get(node.parent_code or "")
            prov, city   = self._get_ancestors(node)
            records.append({
                "adcode":        node.adcode,
                "name":          node.name,
                "level":         node.level,
                "parent_code":   node.parent_code or "",
                "parent_name":   parent.name if parent else "",
                "province_code": prov.adcode  if prov else "",
                "province_name": prov.name    if prov else "",
                "city_code":     city.adcode  if city else "",
                "city_name":     city.name    if city else "",
                "center_lng":    node.center[0]   if node.center   else "",
                "center_lat":    node.center[1]   if node.center   else "",
                "centroid_lng":  node.centroid[0] if node.centroid else "",
                "centroid_lat":  node.centroid[1] if node.centroid else "",
            })
        records.sort(key=lambda r: r["adcode"])
        return records

    def to_search_index(self) -> dict:
        """
        构建省市县三级层级检索索引。
        
        结构：
            {
              "浙江省": {
                "330000": {
                  "name": "浙江省",
                  "cities": {
                    "杭州市": {
                      "330100": {
                        "name": "杭州市",
                        "counties": {
                          "西湖区": [{"adcode": "330106", "name": "西湖区", "center": [...]}]
                        }
                      }
                    }
                  }
                }
              }
            }
        
        特点：
            - 省份按名称为键，内部按代码为键
            - 直辖市自动创建同名虚拟城市节点，保证结构统一
            - 县区名称为键，值为列表（支持同名县区合并）
        """
        result = {}
        
        # 按省份分组
        provinces = {n.adcode: n for n in self._nodes.values() if n.level == "province"}
        
        for prov_code, prov_node in provinces.items():
            prov_name = prov_node.name
            
            # 初始化省级结构
            result[prov_name] = {
                prov_code: {
                    "name": prov_name,
                    "cities": {}
                }
            }
            
            prov_entry = result[prov_name][prov_code]
            
            # 查找该省的所有城市（通过 adcode 前缀匹配）
            prov_prefix = prov_code[:2]
            cities = {
                n.adcode: n for n in self._nodes.values()
                if n.level == "city" and n.adcode.startswith(prov_prefix)
            }
            
            if cities:
                # 普通省份：有多个城市
                for city_code, city_node in cities.items():
                    city_prefix = city_code[:4]
                    city_name = city_node.name
                    
                    prov_entry["cities"][city_name] = {
                        city_code: {
                            "name": city_name,
                            "counties": {}
                        }
                    }
                    
                    city_entry = prov_entry["cities"][city_name][city_code]
                    
                    # 查找该城市的所有县区（通过 adcode 前缀匹配）
                    for county_node in self._nodes.values():
                        if (county_node.level == "county" and 
                            county_node.adcode.startswith(city_prefix)):
                            county_name = county_node.name
                            city_entry["counties"].setdefault(county_name, []).append({
                                "adcode": county_node.adcode,
                                "name": county_node.name,
                                "center": county_node.center
                            })
            else:
                # 直辖市（如北京、上海）：为其创建虚拟城市节点
                prov_entry["cities"][prov_name] = {
                    prov_code: {
                        "name": prov_name,
                        "counties": {}
                    }
                }
                
                city_entry = prov_entry["cities"][prov_name][prov_code]
                
                # 查找该直辖市的所有县区（通过 adcode 前缀匹配）
                for county_node in self._nodes.values():
                    if (county_node.level == "county" and 
                        county_node.adcode.startswith(prov_prefix)):
                        county_name = county_node.name
                        city_entry["counties"].setdefault(county_name, []).append({
                            "adcode": county_node.adcode,
                            "name": county_node.name,
                            "center": county_node.center
                        })
        
        return result

    def _get_ancestors(
        self, node: RegionNode
    ) -> tuple[RegionNode | None, RegionNode | None]:
        """向上追溯，返回 (省级节点, 市级节点)。"""
        prov = city = None
        cur = node
        while cur:
            if cur.level == "province":
                prov = cur
            elif cur.level == "city":
                city = cur
            cur = self._nodes.get(cur.parent_code or "")
        return prov, city


# ─────────────────────────────────────────────────────────────────────────────
# 工具函数
# ─────────────────────────────────────────────────────────────────────────────

def _strip_suffix(name: str) -> str:
    """
    去除行政区划名称的常见后缀，生成短名以支持模糊匹配。

    示例：
        "浙江省"       → "浙江"
        "内蒙古自治区" → "内蒙古"
        "杭州市"       → "杭州"
        "西湖区"       → "西湖"
        "昌平县"       → "昌平"
    """
    # 按长度降序排列，优先匹配更长的后缀
    for suffix in ["特别行政区", "自治区", "回族自治州", "自治州",
                   "地区", "盟", "省", "市", "区", "县", "旗"]:
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)]
    return name


def get_level(code: str) -> str:
    """六位区划代码 → 行政级别字符串。"""
    if code == "100000":
        return "national"
    if code.endswith("0000"):
        return "province"
    if code.endswith("00"):
        return "city"
    return "county"


def build_url(code: str, full: bool) -> str:
    suffix = f"{code}_full.json" if full else f"{code}.json"
    return f"{BASE_URL}/{suffix}"


def parse_properties(props: dict) -> tuple[str, str, list | None, list | None]:
    """
    从 feature.properties 提取关键字段。

    Returns:
        (adcode, name, center, centroid)
        center / centroid 统一为 [lng, lat] 或 None
    """
    adcode   = str(props.get("adcode") or props.get("code") or "").strip()
    name     = str(props.get("name") or "").strip()
    center   = props.get("center")
    centroid = props.get("centroid")

    def _normalize(v) -> list | None:
        """将接口返回的中心点数据统一为 [lng, lat] 列表。"""
        if v is None:
            return None
        if isinstance(v, list) and len(v) >= 2:
            return [float(v[0]), float(v[1])]
        if isinstance(v, dict):
            lng = v.get("lng") or v.get("lon") or v.get("longitude")
            lat = v.get("lat") or v.get("latitude")
            if lng is not None and lat is not None:
                return [float(lng), float(lat)]
        return None

    return adcode, name, _normalize(center), _normalize(centroid)


def extract_coords(geojson: dict) -> list[tuple[float, float]]:
    """
    从 GeoJSON FeatureCollection 提取全部坐标点（去重）。
    递归处理 Polygon / MultiPolygon / GeometryCollection 等所有类型。
    """
    seen:   set[tuple[float, float]]   = set()
    result: list[tuple[float, float]]  = []

    def _walk(obj):
        if isinstance(obj, dict):
            if obj.get("type") == "GeometryCollection":
                for g in obj.get("geometries", []):
                    _walk(g)
            else:
                _walk(obj.get("coordinates", []))
        elif isinstance(obj, list) and obj:
            if isinstance(obj[0], (int, float)):
                pt = (float(obj[0]), float(obj[1]))
                if pt not in seen:
                    seen.add(pt)
                    result.append(pt)
            else:
                for item in obj:
                    _walk(item)

    for feature in geojson.get("features", []):
        _walk(feature.get("geometry") or {})

    return result


def iter_progress(items: list, desc: str = ""):
    """有 tqdm 则显示进度条，否则原样迭代。"""
    return tqdm(items, desc=desc, ncols=80) if HAS_TQDM else iter(items)


# ─────────────────────────────────────────────────────────────────────────────
# HTTP 会话
# ─────────────────────────────────────────────────────────────────────────────

def build_session(retries: int = 3, backoff: float = 1.0) -> requests.Session:
    """创建带指数退避重试的 Session，对 429/5xx 自动重试。"""
    strategy = Retry(
        total=retries,
        backoff_factor=backoff,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
    )
    adapter = HTTPAdapter(max_retries=strategy)
    s = requests.Session()
    s.mount("https://", adapter)
    s.mount("http://",  adapter)
    s.headers.update(REQUEST_HEADERS)
    return s


# ─────────────────────────────────────────────────────────────────────────────
# 主爬取器
# ─────────────────────────────────────────────────────────────────────────────

class GeoFullCrawler:
    """
    全国行政区划 GeoJSON + 坐标 + 名称映射表 一体化爬取器。

    设计要点：
        - 爬取时同步构建 RegionMapping，零额外开销，无需事后二次解析
        - 每个 feature.properties 的 adcode/name/center/centroid 在首次
          遇到时注册进映射表，后续重复出现幂等忽略
        - 父子关系随 _full.json 的解析同步建立，最终形成完整四级树
        - 爬取结束后一次导出三种格式映射表（nested JSON / flat CSV / search index）
        - 支持断点续跑：本地已有文件读缓存，同时补注册映射（force=False）
    """

    def __init__(
        self,
        output_dir: str | Path = "output",
        timeout:    float = 20.0,
        delay:      float = 0.15,
        force:      bool  = False,
    ) -> None:
        """
        Args:
            output_dir: 本地输出根目录
            timeout:    单次 HTTP 请求超时秒数
            delay:      每次成功请求后的等待秒数（防限流）
            force:      True 时忽略本地缓存，强制重新下载
        """
        self.root    = Path(output_dir)
        self.timeout = timeout
        self.delay   = delay
        self.force   = force

        self._session = build_session()
        self._mapping = RegionMapping()
        self._stats: dict[str, dict[str, int]] = defaultdict(
            lambda: {"ok": 0, "skip": 0, "fail": 0}
        )
        self._failed: list[tuple[str, str, str]] = []

        self._init_dirs()

    # ── 目录初始化 ────────────────────────────────────────────────────────

    def _init_dirs(self) -> None:
        for base in ("geojson", "geojson_full"):
            for sub in LEVEL_SUBDIR.values():
                (self.root / base / sub).mkdir(parents=True, exist_ok=True)
        for sub in LEVEL_SUBDIR.values():
            (self.root / "coords" / sub).mkdir(parents=True, exist_ok=True)
        (self.root / "mapping").mkdir(parents=True, exist_ok=True)

    # ── 路径计算 ──────────────────────────────────────────────────────────

    def _geojson_path(self, code: str, full: bool) -> Path:
        base = "geojson_full" if full else "geojson"
        name = f"{code}_full.json" if full else f"{code}.json"
        return self.root / base / LEVEL_SUBDIR[get_level(code)] / name

    def _coords_path(self, code: str) -> Path:
        return self.root / "coords" / LEVEL_SUBDIR[get_level(code)] / f"{code}.csv"

    # ── HTTP ─────────────────────────────────────────────────────────────

    def _fetch_json(self, code: str, full: bool) -> dict | None:
        url = build_url(code, full)
        try:
            r = self._session.get(url, timeout=self.timeout)
            if r.status_code == 404:
                log.debug("404 跳过：%s", url)
                return None
            r.raise_for_status()
            text = r.text.strip()
            if not text or "Error" in text:
                log.warning("接口错误响应，跳过：%s → %.80s", code, text)
                return None
            return r.json()
        except requests.exceptions.Timeout:
            reason = "Timeout"
        except requests.exceptions.HTTPError as e:
            reason = f"HTTP {e.response.status_code}"
        except requests.exceptions.RequestException as e:
            reason = f"Network: {e}"
        except json.JSONDecodeError:
            reason = "InvalidJSON"

        log.error("下载失败 [%s] %s", reason, url)
        self._failed.append((code, url, reason))
        return None

    # ── 映射表注册（核心逻辑）────────────────────────────────────────────

    def _register(self, features: list[dict], parent_code: str | None) -> list[str]:
        """
        将一批 features 注册进 RegionMapping，并建立父子关系。

        Args:
            features:    来自某个 GeoJSON 的 features 列表
            parent_code: 这批 features 的父级 adcode（None 表示全国级）

        Returns:
            本批次所有有效 adcode 列表（供调用方按级别筛选子级）
        """
        codes = []
        for feature in features:
            props = feature.get("properties") or {}
            adcode, name, center, centroid = parse_properties(props)
            if not adcode or not name:
                continue

            node = RegionNode(
                adcode   = adcode,
                name     = name,
                level    = get_level(adcode),
                center   = center,
                centroid = centroid,
            )
            self._mapping.add(node)       # 幂等：已注册则跳过

            if parent_code:
                self._mapping.link(adcode, parent_code)

            codes.append(adcode)
        return codes

    # ── 单 code 处理 ──────────────────────────────────────────────────────

    def _process(
        self,
        code:        str,
        full:        bool,
        parent_code: str | None = None,
    ) -> dict | None:
        """
        下载（或读取缓存）单个 code 的 GeoJSON，并：
            1. 将 features 注册进映射表
            2. 保存 GeoJSON 文件
            3. 提取坐标写入 CSV（仅 full=False，避免父子重叠）

        Returns:
            解析后的 GeoJSON dict，失败返回 None
        """
        level    = get_level(code)
        geo_path = self._geojson_path(code, full)

        # ── 命中本地缓存（断点续跑）──
        if geo_path.exists() and not self.force:
            log.debug("缓存命中：%s", geo_path.name)
            self._stats[level]["skip"] += 1
            data = json.loads(geo_path.read_text(encoding="utf-8"))
            # 缓存场景也需注册，保证映射表完整
            self._register(data.get("features", []), parent_code)
            return data

        # ── 请求接口 ──
        data = self._fetch_json(code, full)
        if data is None:
            self._stats[level]["fail"] += 1
            return None

        time.sleep(self.delay)

        # ── 注册 features → 映射表 ──
        self._register(data.get("features", []), parent_code)

        # ── 保存 GeoJSON ──
        geo_path.write_text(
            json.dumps(data, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )

        # ── 提取坐标（仅 self 版本，避免父子坐标重叠写入） ──
        if not full:
            coords = extract_coords(data)
            if coords:
                with self._coords_path(code).open("w", newline="", encoding="utf-8") as f:
                    w = csv.writer(f)
                    w.writerow(["longitude", "latitude"])
                    w.writerows(coords)
            log.info("✓ %s [%s]  %d 坐标点", code, level, len(coords))
        else:
            log.info("✓ %s [%s] _full", code, level)

        self._stats[level]["ok"] += 1
        return data

    @staticmethod
    def _filter_codes(features: list[dict], level: str) -> list[str]:
        """从 features 列表中筛选指定级别的 adcode。"""
        result = []
        for f in features:
            adcode = str((f.get("properties") or {}).get("adcode") or "")
            if adcode and get_level(adcode) == level:
                result.append(adcode)
        return result

    # ── 主流程 ────────────────────────────────────────────────────────────

    def run(self) -> RegionMapping:
        """
        执行全量爬取，返回构建完成的 RegionMapping。

        流程：全国 → 省 → 市 → 县，每级自动从 _full.json 中解析下一级列表。
        结束后自动调用 save_mapping() 导出三种格式的映射文件。
        """
        log.info("═" * 60)
        log.info("全量爬取开始，输出目录：%s", self.root.resolve())

        # ── Step 1：全国 ──────────────────────────────────────────────────
        log.info("Step 1/4  全国轮廓")
        self._process("100000", full=False)
        nat_full = self._process("100000", full=True)
        if not nat_full:
            log.error("无法获取全国数据，终止。")
            return self._mapping

        # ── Step 2：省级 ──────────────────────────────────────────────────
        prov_codes = self._filter_codes(nat_full.get("features", []), "province")
        log.info("Step 2/4  省级（%d 个）", len(prov_codes))

        city_codes: list[str] = []
        for code in iter_progress(prov_codes, "省级"):
            self._process(code, full=False, parent_code="100000")
            pf = self._process(code, full=True, parent_code=code)  # ← 修复：用省份代码作为父级
            if pf:
                city_codes.extend(
                    self._filter_codes(pf.get("features", []), "city")
                )

        # ── Step 3：地级市 ────────────────────────────────────────────────
        log.info("Step 3/4  地级市（%d 个）", len(city_codes))

        county_codes: list[str] = []
        for code in iter_progress(city_codes, "地级市"):
            # 从已注册节点取父省 code，保证层级关系正确
            node        = self._mapping[code]
            parent_code = node.parent_code if node else None
            self._process(code, full=False, parent_code=parent_code)
            cf = self._process(code, full=True, parent_code=code)  # ← 修复：用城市代码作为父级
            if cf:
                county_codes.extend(
                    self._filter_codes(cf.get("features", []), "county")
                )

        # ── Step 4：县区 ──────────────────────────────────────────────────
        log.info("Step 4/4  县区（%d 个）", len(county_codes))
        for code in iter_progress(county_codes, "县区"):
            node        = self._mapping[code]
            parent_code = node.parent_code if node else None
            self._process(code, full=False, parent_code=parent_code)
            # 县级无 _full 版本

        # ── 导出映射表 ────────────────────────────────────────────────────
        self.save_mapping()
        self._report()
        return self._mapping

    # ── 映射表持久化 ──────────────────────────────────────────────────────

    def save_mapping(self) -> None:
        """
        将 RegionMapping 持久化为三种格式文件：

        region_map.json     层级嵌套结构，适合程序内递归查询
        region_flat.csv     扁平宽表，适合数据库导入 / Excel 查阅
        region_search.json  名称反查索引，适合按名称快速定位 adcode
        """
        d = self.root / "mapping"

        # 1. 层级嵌套 JSON
        p = d / "region_map.json"
        p.write_text(
            json.dumps(self._mapping.to_nested_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        log.info("映射表（嵌套）→ %s", p)

        # 2. 扁平 CSV（utf-8-sig 带 BOM，Excel 直接打开不乱码）
        p    = d / "region_flat.csv"
        rows = self._mapping.to_flat_records()
        if rows:
            with p.open("w", newline="", encoding="utf-8-sig") as f:
                w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
                w.writeheader()
                w.writerows(rows)
        log.info("映射表（扁平）→ %s（%d 条）", p, len(rows))

        # 3. 名称反查索引 JSON
        p = d / "region_search.json"
        p.write_text(
            json.dumps(self._mapping.to_search_index(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        log.info("映射表（检索）→ %s", p)

    # ── 统计报告 ──────────────────────────────────────────────────────────

    def _report(self) -> None:
        log.info("═" * 60)
        log.info("爬取统计：")
        total = {"ok": 0, "skip": 0, "fail": 0}
        for level, s in sorted(self._stats.items()):
            log.info("  %-10s  成功 %-4d  跳过 %-4d  失败 %-4d",
                     level, s["ok"], s["skip"], s["fail"])
            for k in total:
                total[k] += s[k]
        log.info("  %-10s  成功 %-4d  跳过 %-4d  失败 %-4d",
                 "合计", total["ok"], total["skip"], total["fail"])
        log.info("  映射表节点总数：%d", len(self._mapping))

        if self._failed:
            fp = self.root / "failed.json"
            fp.write_text(
                json.dumps(
                    [{"code": c, "url": u, "reason": r} for c, u, r in self._failed],
                    ensure_ascii=False, indent=2,
                ),
                encoding="utf-8",
            )
            log.warning("失败记录 → %s（%d 条）", fp, len(self._failed))

        log.info("═" * 60)

    @property
    def mapping(self) -> RegionMapping:
        """返回构建完成的映射表（run() 后调用）。"""
        return self._mapping


# ─────────────────────────────────────────────────────────────────────────────
# 坐标合并工具（可选后处理）
# ─────────────────────────────────────────────────────────────────────────────

def merge_coords_to_csv(
    output_dir: str | Path,
    levels:   list[str] | None = None,
    out_file: str = "all_coords.csv",
) -> Path:
    """
    将 coords/ 下所有散碎 CSV 合并为带 adcode 和 level 的单一文件。

    输出格式：adcode, level, longitude, latitude
    """
    root   = Path(output_dir)
    levels = levels or list(LEVEL_SUBDIR.keys())
    out    = root / out_file
    total  = 0

    with out.open("w", newline="", encoding="utf-8") as fout:
        w = csv.writer(fout)
        w.writerow(["adcode", "level", "longitude", "latitude"])
        for level in levels:
            for p in sorted((root / "coords" / LEVEL_SUBDIR[level]).glob("*.csv")):
                adcode = p.stem
                with p.open(encoding="utf-8") as fin:
                    reader = csv.reader(fin)
                    next(reader, None)   # 跳过表头
                    for row in reader:
                        if len(row) >= 2:
                            w.writerow([adcode, level, row[0], row[1]])
                            total += 1

    log.info("坐标合并完成：%d 条 → %s", total, out)
    return out


# ─────────────────────────────────────────────────────────────────────────────
# 入口
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":

    # ── 全量爬取 + 实时生成映射表 ─────────────────────────────────────────
    crawler = GeoFullCrawler(
        output_dir ="../output",
        timeout    = 20.0,
        delay      = 0.15,    # 约 6 req/s，安全范围
        force      = False,   # 断点续跑：已下载的文件不重复请求
    )
    mapping = crawler.run()

    # ── 查询示例（run 结束后直接可用，无需读文件）────────────────────────

    # 1. 省市区三级精确查找
    node = mapping.resolve("浙江省", "杭州市", "西湖区")
    if node:
        print(f"adcode={node.adcode}  name={node.name}  center={node.center}")
    # → adcode=330106  name=西湖区  center=[120.12024, 30.22495]

    # 2. 只查到市级
    node = mapping.resolve("广东省", "广州市")
    if node:
        print(node.adcode, node.name)
    # → 440100 广州市

    # 3. 按 adcode 直接取节点
    node = mapping["110000"]
    if node:
        print(node.name, [c.name for c in node.children])
    # → 北京市 ['市辖区', '县']

    # 4. 关键字模糊搜索（全国范围）
    for r in mapping.search("海淀"):
        print(f"  {r.name} [{r.adcode}] level={r.level}")

    # 5. 两地距离计算示例
    distance = mapping.distance_between("浙江省-杭州市-西湖区", "天津市-河东区")
    if distance is not None:
        print(f"距离：{distance:.2f} 公里")

    # ── 可选：合并全部坐标为单一 CSV ──────────────────────────────────────
    # merge_coords_to_csv("output", levels=["province", "city", "county"])