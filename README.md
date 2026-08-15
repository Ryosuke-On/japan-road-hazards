# japan-road-hazards

OpenStreetMap から抽出した、日本の**多車線の信号交差点**と**踏切**の位置データ。

車の運転で注意が要る地点を、経路に沿って事前に確認するためのもの。
[MEG Route](https://github.com/Ryosuke-On) の難所レイヤー用に作ったが、データ単体で使える。

## 内容

| kind | 意味 |
|---|---|
| `junction3` | 3車線の道路上にある信号交差点 |
| `junction4plus` | 4車線以上の道路上にある信号交差点 |
| `levelCrossing` | 踏切（`railway=level_crossing`） |

`data/meta.json` に出典・生成日・件数、`data/tiles/{latIdx}_{lngIdx}.json` に
GeoJSON の FeatureCollection が入っている。

タイルは緯度経度を 0.2 度四方（本州付近で約22km×18km）で切ったもの。
タイルキーは `floor(lat / 0.2)_floor(lng / 0.2)`。
経路が通るタイルだけを読めば済むので、全国分を持っていても読み込みは軽い。

```jsonc
// data/tiles/173_679.json
{
  "type": "FeatureCollection",
  "features": [
    {
      "type": "Feature",
      "geometry": { "type": "Point", "coordinates": [135.804800, 34.685100] },
      "properties": { "id": "junction4plus-123456789", "kind": "junction4plus", "lanes": 4 }
    }
  ]
}
```

## 上下線分離（`data-median/`）

中央分離帯のある道路がどこにあるかを、約25m四方の格子で持つ。
進行方向の右側にある店へ「分離帯があって寄れないかも」と注意するための判定材料。

`data-median/tiles/{latIdx}_{lngIdx}.json` は `{"d": [差分, 差分, ...]}` の形。
昇順に並べたセル番号の差分で、復元すると `セル番号 = 累積和`。
セル番号は `タイル内の緯度方向index * 900 + 経度方向index`。

**判定方法**: `oneway=yes` の幹線（motorway/trunk/primary/secondary・2車線以上）のうち、
**45m以内に逆向きの一方通行が並走しているもの**だけを残している。
一方通行と上下線分離は別物で、前者だけを見ると御堂筋のような一方通行の幹線まで
拾ってしまうため（大阪市街のルートで94%が該当してしまい情報にならなかった）。
相方まで確かめると69%まで下がり、郊外のルートでは0%になる。

なお、2車線以上の一方通行の幹線は日本ではほぼ全部が上下線分離の片側だった
（相方までの距離の中央値11.2m）。相方のいない一方通行は例外側にあたる。

## ライセンス

このデータは OpenStreetMap の派生データベースであり、**ODbL 1.0** で提供する。

> Contains information from OpenStreetMap, which is made available under the
> [Open Database License (ODbL)](https://opendatacommons.org/licenses/odbl/1-0/).

元データ: © OpenStreetMap contributors — https://www.openstreetmap.org/copyright

利用する場合は同じく ODbL の条件に従うこと（出典表示と、改変した派生データベースの同一条件での提供）。

## 再生成の手順

```bash
python3 -m venv .venv && .venv/bin/pip install osmium
curl -L -o japan-latest.osm.pbf https://download.geofabrik.de/asia/japan-latest.osm.pbf
.venv/bin/python prepare_road_hazards.py japan-latest.osm.pbf --out data
```

## 抽出方法

素直に書くと way のジオメトリ復元（＝全ノードの座標キャッシュ）が必要になり、
日本全体で数GBのメモリ／ディスクを使う。これを避けるため2パス構成にしてある。

1. **パス1**: 信号ノード（`highway=traffic_signals`）と踏切ノード（`railway=level_crossing`）を集める。
   信号は全国でも数十万件なので軽い
2. **パス2**: `lanes>=3` の道路（`highway` が主要道路種別のもの）の node ref を、その集合と突き合わせる

ノード自身が座標を持っているため、座標キャッシュが要らない。

## 既知の限界

- **`lanes` タグが付いていない道路は検出できない。** OSM のタグ付けに依存するため網羅的ではない
- 車線数は道路（way）に付いたタグで、交差点そのものの形状ではない。
  交差点を挟んで車線数が変わる場合は、その交差点に接する道路の**最大値**を採っている
- `railway=crossing`（歩行者用）は含めない。車向けの `level_crossing` のみ
