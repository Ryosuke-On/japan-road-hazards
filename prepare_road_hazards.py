#!/usr/bin/env python3
"""OpenStreetMap から道路の難所（多車線の信号交差点・踏切）を事前抽出してタイル化する。

なぜ事前計算するのか:
  Web版はこれらを Overpass API のランタイム呼び出しで取っていたが、公開Overpassは
  「アプリからの常用」を利用ポリシーで想定していない。リリースするアプリから叩くのは
  踏んではいけない側なので、配布物に焼き込む方式へ移す。

なぜ2パスで、ノード座標キャッシュを使わないのか:
  多車線交差点は「lanes>=3 の道路の上にある信号ノード」。素直にやると way の
  ジオメトリ復元（＝全ノードの座標キャッシュ）が要り、日本全体で数GBのメモリ/ディスクを食う。
  代わりに、
    パス1: 信号ノードと踏切ノードだけを集める（信号は全国でも数十万件なので軽い）
    パス2: lanes>=3 の道路の node ref を、その集合と突き合わせる
  とすると座標キャッシュが要らない。ノード自身が座標を持っているため。

出力（事故多発地点データと同じタイル方式なので、アプリ側のローダーが同型になる）:
  out/meta.json                       出典・生成日・tileDeg
  out/tiles/{latIdx}_{lngIdx}.json    GeoJSON FeatureCollection

ライセンス:
  元データは © OpenStreetMap contributors（ODbL）。ここで作る抽出物は ODbL の
  「派生データベース」にあたるため、**生成物も ODbL で公開する必要がある**。
  アプリに同梱するなら、同じ抽出物を公開リポジトリにも置くこと。
"""

import argparse
import json
import math
import pathlib
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone

import osmium

# 多車線判定の対象にする道路種別。歩道・農道等に付いた lanes は拾わない
ROAD_TYPES = {
    "motorway", "trunk", "primary", "secondary", "tertiary",
    "unclassified", "residential",
    "motorway_link", "trunk_link", "primary_link", "secondary_link", "tertiary_link",
}

# タイル一辺の度数。事故多発地点データと揃える（アプリ側のタイルキー計算を共通化するため）
TILE_DEG = 0.2

# 何車線から「多車線交差点」とみなすか
LANES_MIN = 3
# 4車線以上は別レイヤーにする（Web版の「交差点3車線」「交差点4車線以上」に対応）
LANES_HEAVY = 4

_INT_PATTERN = re.compile(r"\d+")


def parse_lanes(value: str | None) -> int:
    """lanes タグを整数にする。「2;3」のような複数値は最大を採る。"""
    if not value:
        return 0
    found = _INT_PATTERN.findall(value)
    return max((int(n) for n in found), default=0)


def collect_signals_and_crossings(
    pbf: pathlib.Path,
) -> tuple[dict[int, tuple[float, float]], list[tuple[int, float, float, str | None]]]:
    """パス1: 信号ノードと踏切ノードを集める。

    日本のPBFはノードが数億件あり、全件をPythonのコールバックに通すと現実的な時間で終わらない。
    `osmium.filter.TagFilter` はC++側で振り分けるので、該当タグを持つノードだけがPythonに来る。
    """
    signals: dict[int, tuple[float, float]] = {}
    crossings: list[tuple[int, float, float, str | None]] = []

    processor = osmium.FileProcessor(str(pbf), osmium.osm.NODE).with_filter(
        # level_crossing = 車道の踏切。railway=crossing（歩行者用）は車向けではないので入れない
        osmium.filter.TagFilter(
            ("highway", "traffic_signals"), ("railway", "level_crossing")
        )
    )
    for node in processor:
        if not node.location.valid():
            continue
        lat, lon = node.location.lat, node.location.lon
        if node.tags.get("highway") == "traffic_signals":
            signals[node.id] = (lat, lon)
        if node.tags.get("railway") == "level_crossing":
            crossings.append((node.id, lat, lon, node.tags.get("name")))
    return signals, crossings


def count_lanes_at_signals(pbf: pathlib.Path, signal_ids: set[int]) -> dict[int, int]:
    """パス2: lanes>=3 の道路上にある信号ノードへ、最大車線数を記録する。

    `KeyFilter("lanes")` で lanes タグを持つ way だけに絞る（大半の way はここで落ちる）。
    """
    lanes_by_node: dict[int, int] = {}
    processor = osmium.FileProcessor(str(pbf), osmium.osm.WAY).with_filter(
        osmium.filter.KeyFilter("lanes")
    )
    for way in processor:
        if way.tags.get("highway") not in ROAD_TYPES:
            continue
        lanes = parse_lanes(way.tags.get("lanes"))
        if lanes < LANES_MIN:
            continue
        for node_ref in way.nodes:
            node_id = node_ref.ref
            if node_id in signal_ids and lanes > lanes_by_node.get(node_id, 0):
                lanes_by_node[node_id] = lanes
    return lanes_by_node


def tile_key(lat: float, lng: float, tile_deg: float = TILE_DEG) -> str:
    """タイルキー。アプリ側（Swift の RoadHazardStore）も同じ式で計算すること。"""
    return f"{math.floor(lat / tile_deg)}_{math.floor(lng / tile_deg)}"


def feature(node_id: int, lat: float, lng: float, kind: str, **props) -> dict:
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [round(lng, 6), round(lat, 6)]},
        "properties": {"id": f"{kind}-{node_id}", "kind": kind, **props},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pbf", type=pathlib.Path, help="Geofabrik 等の .osm.pbf")
    parser.add_argument(
        "--out", type=pathlib.Path, default=pathlib.Path(__file__).parent / "out",
        help="出力ディレクトリ",
    )
    args = parser.parse_args()

    if not args.pbf.exists():
        sys.exit(f"エラー: {args.pbf} が見つかりません")

    print(f"パス1: 信号・踏切ノードを収集 ({args.pbf.name})", flush=True)
    signals, crossings = collect_signals_and_crossings(args.pbf)
    print(f"  信号 {len(signals):,}件 / 踏切 {len(crossings):,}件", flush=True)

    print("パス2: lanes>=3 の道路と突き合わせ", flush=True)
    lanes_by_node = count_lanes_at_signals(args.pbf, set(signals))
    print(f"  多車線の信号交差点 {len(lanes_by_node):,}件", flush=True)

    tiles: dict[str, list[dict]] = defaultdict(list)
    for node_id, lanes in lanes_by_node.items():
        lat, lon = signals[node_id]
        kind = "junction4plus" if lanes >= LANES_HEAVY else "junction3"
        tiles[tile_key(lat, lon)].append(feature(node_id, lat, lon, kind, lanes=lanes))
    for node_id, lat, lon, name in crossings:
        props = {"name": name} if name else {}
        tiles[tile_key(lat, lon)].append(feature(node_id, lat, lon, "levelCrossing", **props))

    out_dir = args.out
    tiles_dir = out_dir / "tiles"
    tiles_dir.mkdir(parents=True, exist_ok=True)
    for existing in tiles_dir.glob("*.json"):
        existing.unlink()

    total = 0
    for key, features in tiles.items():
        total += len(features)
        (tiles_dir / f"{key}.json").write_text(
            json.dumps({"type": "FeatureCollection", "features": features}, ensure_ascii=False),
            encoding="utf-8",
        )

    counts = defaultdict(int)
    for features in tiles.values():
        for f in features:
            counts[f["properties"]["kind"]] += 1

    meta = {
        "source": "© OpenStreetMap contributors",
        "sourceUrl": "https://www.openstreetmap.org/copyright",
        "license": "ODbL 1.0",
        # ODbL の share-alike を満たすための、この抽出物自体の公開先
        "repository": "https://github.com/Ryosuke-On/japan-road-hazards",
        # ODbL の share-alike により、この抽出物自体も ODbL で公開する必要がある
        "note": "OpenStreetMap のデータを加工して作成した派生データベースです（ODbL 1.0）。",
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "tileDeg": TILE_DEG,
        "tileCount": len(tiles),
        "featureCount": total,
        "counts": dict(counts),
    }
    (out_dir / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"\n出力: {out_dir}")
    print(f"  タイル {len(tiles):,}枚 / 地点 {total:,}件")
    for kind, count in sorted(counts.items()):
        print(f"    {kind}: {count:,}件")


if __name__ == "__main__":
    main()
