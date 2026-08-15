#!/usr/bin/env python3
"""OpenStreetMap から「上下線が分離していそうな道路」の位置を事前抽出してタイル化する。

用途:
  進行方向の右側にあるスポットへ「⚠️分離帯かも」を出すための判定材料。
  Web版（js/overpass.js checkMedianStrips）は投影点の周囲25mに oneway の道路があるかを
  Overpass へ都度問い合わせていたが、公開Overpassはアプリからの常用を想定していないため
  事前計算へ移す。

Web版との違い（誤検知を潰している）:
  Web版は「周囲に oneway=yes の道路があるか」だけを見ていたが、**一方通行と上下線分離は別物**。
  御堂筋のような一方通行の幹線も該当してしまい、大阪市街のルートでは経路の94%が
  該当してしまう（＝バッジが常時点灯して情報にならない）。

  上下線分離の本来の特徴は「逆向きの一方通行が並走していること」なので、
  対向する相方が近くにあるかまで確かめる。相方が無い一方通行は、単なる一方通行として落とす。

なぜ3パスなのか:
  道路の「線」が必要なので way のジオメトリ復元が要る。素直に座標キャッシュを持つと
  日本全体で数GB食うため、対象の way が参照するノードだけを2パス目で集める
  （対象は98,012本・ノード82万件程度なので、辞書に載せても数十MBで収まる）。
    パス1: 対象 way の node ID を集める
    パス2: その ID のノードだけ座標を集める
    パス3: way を線として復元し、25m格子のセルへ塗る

出力:
  out-median/meta.json                  出典・格子の定義
  out-median/tiles/{latIdx}_{lngIdx}.json  そのタイル内で道路が通るセルの一覧（差分符号化）

ライセンス:
  元データは © OpenStreetMap contributors（ODbL）。抽出物も ODbL で公開する必要がある。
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

# 上下線分離が起こりうる道路種別。Web版の6種から tertiary / unclassified を落としている
ROAD_TYPES = {"motorway", "trunk", "primary", "secondary"}
# 片側の車線数の下限。1車線の一方通行は細街路の可能性が高い
MIN_LANES = 2

# タイル一辺の度数。他のデータと揃える
TILE_DEG = 0.2
# 1タイルの一辺をこの数で割って格子にする。0.2度 / 900 ≒ 24.7m（Web版の判定半径25mに合わせた）
CELLS_PER_TILE = 900
CELL_DEG = TILE_DEG / CELLS_PER_TILE

# 線をセルへ塗るときの刻み(m)。セル一辺より細かくしないと塗り残しが出る
SAMPLE_STEP_M = 10.0

# 上下線分離の判定: 相方の対向路線を探す距離(m)。
# 中央分離帯つきの道路は上下線が10〜40mほど離れて描かれることが多い
PAIR_SEARCH_M = 45.0
# 「対向」とみなす方位角の差(度)。180度からこの範囲内なら逆向きとみなす
PAIR_ANGLE_TOLERANCE_DEG = 35.0
# 相方探索に使う格子の一辺(m)。PAIR_SEARCH_M 以上にして3x3で探索範囲を覆う
PAIR_GRID_M = 50.0

_INT_PATTERN = re.compile(r"\d+")


def parse_lanes(value: str | None) -> int:
    if not value:
        return 0
    return max((int(n) for n in _INT_PATTERN.findall(value)), default=0)


def is_target(way) -> bool:
    return (
        way.tags.get("highway") in ROAD_TYPES
        and parse_lanes(way.tags.get("lanes")) >= MIN_LANES
    )


def collect_node_ids(pbf: pathlib.Path) -> set[int]:
    """パス1: 対象 way が参照するノードIDを集める。"""
    ids: set[int] = set()
    processor = osmium.FileProcessor(str(pbf), osmium.osm.WAY).with_filter(
        osmium.filter.TagFilter(("oneway", "yes"))
    )
    for way in processor:
        if not is_target(way):
            continue
        for node_ref in way.nodes:
            ids.add(node_ref.ref)
    return ids


def collect_coords(pbf: pathlib.Path, ids: set[int]) -> dict[int, tuple[float, float]]:
    """パス2: 必要なノードの座標だけを集める。

    フィルタ無しで回すと日本の全ノード（数億件）が Python に来て現実的な時間で終わらない。
    `IdFilter` はC++側で振り分けるので、対象のノードだけが届く。
    """
    coords: dict[int, tuple[float, float]] = {}
    processor = osmium.FileProcessor(str(pbf), osmium.osm.NODE).with_filter(
        osmium.filter.IdFilter(ids)
    )
    for node in processor:
        if node.location.valid():
            coords[node.id] = (node.location.lat, node.location.lon)
    return coords


def sample_directed_points(
    pbf: pathlib.Path, coords: dict[int, tuple[float, float]]
) -> list[tuple[float, float, float]]:
    """パス3: way を線として復元し、進行方向つきの点列へ刻む。

    戻り値は (緯度, 経度, 方位角[度]) の一覧。
    """
    samples: list[tuple[float, float, float]] = []
    processor = osmium.FileProcessor(str(pbf), osmium.osm.WAY).with_filter(
        osmium.filter.TagFilter(("oneway", "yes"))
    )
    for way in processor:
        if not is_target(way):
            continue
        points = [coords[n.ref] for n in way.nodes if n.ref in coords]
        for start, end in zip(points, points[1:]):
            samples.extend(sample_segment(start, end))
    return samples


def sample_segment(
    start: tuple[float, float], end: tuple[float, float]
) -> list[tuple[float, float, float]]:
    """線分を SAMPLE_STEP_M ごとに刻む。各点は線分の進行方向を持つ。"""
    lat1, lon1 = start
    lat2, lon2 = end
    mid_lat = (lat1 + lat2) / 2
    dy = (lat2 - lat1) * 111_132
    dx = (lon2 - lon1) * 111_320 * math.cos(math.radians(mid_lat))
    length = math.hypot(dx, dy)
    if length == 0:
        return []
    bearing = math.degrees(math.atan2(dx, dy)) % 360
    steps = max(1, int(length / SAMPLE_STEP_M))
    out = []
    for i in range(steps + 1):
        t = i / steps
        out.append((lat1 + (lat2 - lat1) * t, lon1 + (lon2 - lon1) * t, bearing))
    return out


def keep_divided_only(
    samples: list[tuple[float, float, float]]
) -> list[tuple[float, float]]:
    """対向する相方が近くにある点だけを残す（＝上下線分離らしい箇所）。

    一方通行であっても相方の対向路線が無ければ、それは単なる一方通行なので落とす。
    ここを入れないと、御堂筋のような一方通行の幹線まで拾ってしまう。
    """
    grid: dict[tuple[int, int], list[tuple[float, float, float]]] = defaultdict(list)
    lat_step = PAIR_GRID_M / 111_132
    for lat, lon, bearing in samples:
        lon_step = PAIR_GRID_M / (111_320 * math.cos(math.radians(lat)))
        grid[(int(lat / lat_step), int(lon / lon_step))].append((lat, lon, bearing))

    kept: list[tuple[float, float]] = []
    for lat, lon, bearing in samples:
        lon_step = PAIR_GRID_M / (111_320 * math.cos(math.radians(lat)))
        gy, gx = int(lat / lat_step), int(lon / lon_step)
        found = False
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for olat, olon, obearing in grid.get((gy + dy, gx + dx), ()):
                    diff = abs(bearing - obearing) % 360
                    diff = min(diff, 360 - diff)
                    # 逆向き（180度に近い）でなければ相方ではない
                    if abs(diff - 180) > PAIR_ANGLE_TOLERANCE_DEG:
                        continue
                    ddy = (olat - lat) * 111_132
                    ddx = (olon - lon) * 111_320 * math.cos(math.radians(lat))
                    if math.hypot(ddx, ddy) <= PAIR_SEARCH_M:
                        found = True
                        break
                if found:
                    break
            if found:
                break
        if found:
            kept.append((lat, lon))
    return kept


def add_cell(tiles: dict[str, set[int]], lat: float, lon: float) -> None:
    """緯度経度を（タイルキー, タイル内のセル番号）へ落として登録する。"""
    tile_lat = math.floor(lat / TILE_DEG)
    tile_lon = math.floor(lon / TILE_DEG)
    # タイル内の位置を 0..CELLS_PER_TILE-1 に落とす。
    # 浮動小数の誤差で端がはみ出しうるのでクランプする
    local_lat = min(CELLS_PER_TILE - 1, int((lat - tile_lat * TILE_DEG) / CELL_DEG))
    local_lon = min(CELLS_PER_TILE - 1, int((lon - tile_lon * TILE_DEG) / CELL_DEG))
    tiles[f"{tile_lat}_{tile_lon}"].add(local_lat * CELLS_PER_TILE + local_lon)


def delta_encode(cells: set[int]) -> list[int]:
    """昇順に並べて差分にする。隣り合うセルが多いので、そのまま並べるより桁数が減る。"""
    ordered = sorted(cells)
    out: list[int] = []
    previous = 0
    for value in ordered:
        out.append(value - previous)
        previous = value
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pbf", type=pathlib.Path, help="Geofabrik 等の .osm.pbf")
    parser.add_argument(
        "--out", type=pathlib.Path, default=pathlib.Path(__file__).parent / "out-median"
    )
    args = parser.parse_args()

    if not args.pbf.exists():
        sys.exit(f"エラー: {args.pbf} が見つかりません")

    print(f"パス1: 対象wayのノードIDを収集 ({args.pbf.name})", flush=True)
    ids = collect_node_ids(args.pbf)
    print(f"  ノード {len(ids):,}件", flush=True)

    print("パス2: 該当ノードの座標を収集", flush=True)
    coords = collect_coords(args.pbf, ids)
    print(f"  座標 {len(coords):,}件", flush=True)

    print("パス3: 道路を進行方向つきの点列へ刻む", flush=True)
    samples = sample_directed_points(args.pbf, coords)
    print(f"  標本 {len(samples):,}点", flush=True)

    print("パス4: 対向する相方がある点だけ残す（上下線分離の判定）", flush=True)
    divided = keep_divided_only(samples)
    ratio = len(divided) / max(1, len(samples))
    print(f"  残り {len(divided):,}点 ({ratio:.0%})", flush=True)

    tiles: dict[str, set[int]] = defaultdict(set)
    for lat, lon in divided:
        add_cell(tiles, lat, lon)
    total_cells = sum(len(c) for c in tiles.values())
    print(f"  タイル {len(tiles):,}枚 / セル {total_cells:,}個", flush=True)

    tiles_dir = args.out / "tiles"
    tiles_dir.mkdir(parents=True, exist_ok=True)
    for existing in tiles_dir.glob("*.json"):
        existing.unlink()
    for key, cells in tiles.items():
        (tiles_dir / f"{key}.json").write_text(
            json.dumps({"d": delta_encode(cells)}, separators=(",", ":")), encoding="utf-8"
        )

    meta = {
        "source": "© OpenStreetMap contributors",
        "sourceUrl": "https://www.openstreetmap.org/copyright",
        "license": "ODbL 1.0",
        "repository": "https://github.com/Ryosuke-On/japan-road-hazards",
        "note": "OpenStreetMap のデータを加工して作成した派生データベースです（ODbL 1.0）。",
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "tileDeg": TILE_DEG,
        "cellsPerTile": CELLS_PER_TILE,
        "roadTypes": sorted(ROAD_TYPES),
        "minLanes": MIN_LANES,
        "pairSearchM": PAIR_SEARCH_M,
        "pairAngleToleranceDeg": PAIR_ANGLE_TOLERANCE_DEG,
        "tileCount": len(tiles),
        "cellCount": total_cells,
    }
    (args.out / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    size = sum(f.stat().st_size for f in tiles_dir.glob("*.json"))
    print(f"\n出力: {args.out}  ({size / 1024 / 1024:.1f}MB)")


if __name__ == "__main__":
    main()
