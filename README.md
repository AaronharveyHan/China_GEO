# China GEO Full Crawler

全国行政区划 GeoJSON 与坐标数据全量爬取工具。

## 介绍

本项目用于从阿里云 DataV 地理数据服务（areas_v3）抓取中国行政区划的 GeoJSON 数据、坐标点数据，并生成省市区名称与行政编码映射表。

爬取策略：
- 从全国级 `100000` 开始
- 解析省级 `_full.json` 数据获取省级列表
- 解析地级市 `_full.json` 数据获取市级列表
- 解析县区级 `*.json` 数据获取县区坐标

项目会生成以下输出目录结构：

```
output/
├── geojson/            原始 GeoJSON（自身轮廓）
├── geojson_full/       原始 GeoJSON（含直属子区域边界）
├── coords/             各区划坐标点 CSV
└── mapping/            名称→编码映射表
```

## 依赖

- Python 3.8+
- requests
- tqdm（可选，用于进度条显示）

安装依赖：

```bash
pip install requests tqdm
```

## 使用方法

在项目根目录运行：

```bash
python China_geo_full_crawler.py
```

默认设置如下：
- 输出根目录：`../output`
- 请求超时：20 秒
- 请求延迟：0.15 秒
- `force=False`：支持断点续跑，已下载文件不重复请求

如需修改参数，可以直接编辑 `China_geo_full_crawler.py` 中 `GeoFullCrawler` 的构造参数。

## 输出文件说明

- `output/geojson/`：每个区划自身的 GeoJSON 文件
- `output/geojson_full/`：每个区划与其直属子区划边界的 GeoJSON 文件
- `output/coords/`：每个区划的坐标点 CSV
- `output/mapping/region_map.json`：层级嵌套结构的行政区划映射
- `output/mapping/region_flat.csv`：扁平宽表映射，适合数据库或 Excel
- `output/mapping/region_search.json`：名称反查索引，支持模糊检索

## 功能亮点

- 一体化爬取 GeoJSON、坐标与映射表
- 自动构建省市县三级映射关系
- 支持名称精确查找、模糊搜索、三级联查
- 支持两地中心点距离计算
- 可选将所有坐标合并为单个 CSV

## 附加工具

项目中提供 `merge_coords_to_csv()` 方法，可将 `coords/` 下的 CSV 合并为单一文件：

```python
merge_coords_to_csv("output", levels=["province", "city", "county"])
```

## 目录结构

```
China_GEO/
├── China_geo_full_crawler.py
├── README.md
└── output/
    ├── coords/
    ├── geojson/
    ├── geojson_full/
    └── mapping/
```

## 联系

如需扩展或调整抓取策略，可直接修改 `China_geo_full_crawler.py` 中的类与流程逻辑。