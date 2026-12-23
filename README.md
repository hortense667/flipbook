# flipbook — パラパラ漫画 面付けツール

動画や連番画像を渡すと、A4 両面印刷用の面付け PDF と、めくったときの見え方を確かめるプレビュー動画を作る。

```
python flipbook.py examples/test_flipmania.toml
```

出力（`output` で指定した名前）

| ファイル | 内容 |
|---|---|
| `<output>.pdf` | 印刷用。**両面・長辺とじ・実際のサイズ（100%）** で印刷する |
| `<output>_preview.mp4` | めくったときの見え方。左がカラー、右がモノクロ印刷のイメージ |
| `<output>_cache/` | 選ばれたコマ（JPEG）。確認用 |

必要なもの：Python 3.11 以上と、次のライブラリ。

```
pip install -r requirements.txt
```

プレビュー動画を作るには `ffmpeg` も必要（なければプレビューだけ飛ばして PDF は作る）。Windows・Mac・Linux で動くように書いてあるが、確認済みなのは Windows のみ。日本語フォントが見つからないときは、設定の `*_label_font` にフォントファイルのパスを直接書く。

## 判型（`format`）

本の綴じ側を A4 の左右の端に置き、右列は 180 度回して並べる。左右は綴じ代として紙の端まで使うので、余白はいらない。上下には、プリンタが印刷できない余白 `margin`（初期値 5mm）と、裁断線を印刷する帯 `mark`（初期値 3mm）をとる。絵は上下と小口に `bleed`（初期値 3mm）はみ出させて裁ち落としにする。本の高さは A4 をちょうど割り切るように自動で決まるので、捨てる部分は最小になる。

| format | A4 あたり | 本の大きさ | 絵の幅 | 近い市販品 |
|---|---|---|---|---|
| `pattern` | 8 冊（4 段） | 102 × 64.3 mm | 87 mm | 模様を見せる本 |
| `flipmania` | 10 冊（5 段） | 102 × 50.2 mm | 70 mm | FLIPMANIA |
| `seigensha` | 12 冊（6 段） | 102 × 40.8 mm | 65 mm | 青幻社 |

細かく変えたいときは `[book]` で上書きする。

```toml
format = "flipmania"
[book]
binding = 25      # 綴じ側の白い部分の幅（mm）。絵の幅 = 本の幅 − binding
rows = 5          # A4 の段数（高さは自動）
# height = 50     # 高さを固定したいとき
# width = 100     # 本の幅（初期値は A4 の半分 − bleed）
```

## 本の割り当て（`[[books]]`）

`count` で何冊分にするかを指定する。合計が A4 の冊数に足りないときは、書いた順に繰り返して埋める。1 つしか書かなければ全部が同じ本になる。

```toml
[[books]]
count = 4
front = "a.mp4"                 # 表から読むパラパラ
back  = "frames/b/"             # 裏返して読むパラパラ（省略可）

[[books]]
count = 2
front = { source = "c.mp4", start = 1.5, end = 6.0, focus = [0.5, 0.3] }
```

`front` / `back` には動画ファイルか、連番画像の入ったフォルダを指定する。表に書けるオプション：

| キー | 意味 |
|---|---|
| `start` / `end` | 動画の使う範囲（秒） |
| `first` / `last` | 連番画像の使う範囲（番号） |
| `frame_mode` | `adaptive`（初期値）：見た目の変化が大きいところに多くのページを割り当てる。`uniform`：時間で等間隔 |
| `time_weight` | `adaptive` で時間の経過をどれだけ混ぜるか（0〜1、初期値 0.2）。ゆっくり変化する終盤にもページを回したいときは上げる |
| `orientation` | `landscape`（左綴じ、初期値）／`portrait`（上綴じ）／`portrait-bottom`（下綴じ） |
| `fit` | `auto`（初期値）／`cover`（切り抜いて面いっぱい）／`contain`（余白を入れて全体を収める）。`auto` では切り落としが `max_crop`（初期値 35%）を超えると `contain` にする |
| `focus` | 切り抜くときに残す位置 [横, 縦]（0〜1、初期値は中央 [0.5, 0.5]） |
| `name` | 同じ動画を別の範囲で使うときの区別用の名前 |

### 縦長の素材（上綴じ・下綴じ）

スマホの縦動画など縦長の素材は `orientation = "portrait"` にする。本ごと 90 度回して綴じ側を上にする「上綴じ」で、読む人は綴じ側を上にして持ち、下の端をめくる（メモ帳と同じ）。`"portrait-bottom"` にすると綴じ側が下になり、上の端をめくる。

## そのほかの設定

```toml
pages = 64            # ページ数 = 紙の枚数（表紙は別に 1 枚）
duplex = true         # 両面にする（裏は 64 ページ目が 1 コマ目になる）
number_start = 2      # vol. 番号の始まり
fps = 20              # プレビューのめくる速さ（ページ/秒）
label = true          # 綴じ代に小さな丁合い用の番号を入れる

[staple]
positions = [0.25, 0.75]   # ステープラーの位置（本の高さに対する割合）
                           # "cover" にすると、表紙の絵の上端と下端を中心に置く
length = 10                # 案内線の長さ（mm）

[cover]                    # 省略すると表紙なし
front = "assets/cover.png"
front_label = "vol.{n}"                     # 画像のこの枠を白で消して文字を入れる
front_label_box = [452, 482, 595, 526]      # 枠（画像のピクセル座標）
front_label_font = "latin-bold"             # フォント名（gothic / gothic-bold / latin-bold）かファイルのパス
front_inset = 4                             # 表紙の絵の周りの余白（mm）。大きくすると絵が小さくなる
front_shift = -2                            # 綴じ側から離す量（mm、マイナスで綴じ側へ）
back = "assets/colophon.png"
back_label = "チューリングパターン・パラパラブック vol.{n}"
back_label_box = [490, 344, 979, 378]
back_label_align = "right"
back_label_font = "gothic-bold"
back_shift = -2
```

## 印刷と製本

- 印刷：両面・長辺とじ・実際のサイズ（100%）
- 裁断：黒い線が裁断位置。絵の上には線を引かず、綴じ代と紙の上下の余白に延長線を入れてある。綴じ側は紙の端なので切らなくてよい
- 綴じ：表紙を上にして重ね、グレーの案内線の位置でステープラーを打つ

## ライセンス

[MIT License](LICENSE)
