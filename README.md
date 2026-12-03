# MeshFox

各PCのSQLiteログを、cr-sqlite(CRDT)でマージし、OneDrive経由で端末間に同期します。

## 使い方
1. `start.bat` をダブルクリック。
2. 初回だけ `config.yaml` がメモ帳で開きます。`source_dirs` にSQLiteのあるフォルダを書いて保存します。
3. あとは自動です(Python確認 → 仮想環境 → PyYAML → 初期化 → 最小化ウィンドウで常駐)。
4. 各PCで同じ手順を行います。`shared_dir` は全PCで同じOneDriveフォルダを指してください。

ログイン時に自動起動する場合は `autostart_on.bat`、解除は `autostart_off.bat`。
停止は最小化ウィンドウを閉じます。

## 仕組み
- 作業用DB(`%LOCALAPPDATA%\MeshFox\sync.db`)は OneDrive の外に置きます。
- 取り込み元のSQLiteは読み取り専用で開き、スナップショットから全テーブルを `records` テーブルに取り込みます。
  - キーは主キー(なければ rowid)。行の追加・更新・削除が検出されます。
  - FTS5などの仮想テーブルは対象外です。
- `records` を cr-sqlite の CRR にして、自端末の変更だけを `shared_dir\changes-<端末名>-<ID>.jsonl` に追記します。
- 他端末のjsonlを読み、`crsql_changes` に適用します。端末ごとに別ファイルなので、OneDriveの競合は起きません。
- 変更ファイルが `compact_threshold_mb` を超えると、現在の状態だけで作り直します。

## 結果の見方
`sync.db` の `records` テーブルにマージ済みデータが入ります(`device`, `src`, `tbl`, `rowkey`, `data`(JSON))。

```
.venv\Scripts\python meshfox.py status
.venv\Scripts\python meshfox.py dump --out merged.jsonl
.venv\Scripts\python meshfox.py once      # 1回だけ同期
```
ログは `%LOCALAPPDATA%\MeshFox\sync.log` にあります。

## 注意
- `shared_dir` は OneDrive で「常にこのデバイスに保持」にしてください。
- cr-sqlite はWindows向けv0.16.3のDLLを `vendor\` に同梱しています(MIT)。Pythonは python.org 版を推奨します(拡張のロードに対応)。
- 端末名(`device_name`)は端末ごとに変えてください。
- SQLiteのスキーマは固定していません。列は `data` のJSONにまとめて入ります。
