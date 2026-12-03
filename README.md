# MeshFox

MeshFox merges SQLite logs from individual PCs using cr-sqlite (CRDT) and synchronizes them across devices via OneDrive.

## Usage

1. Double-click `start.bat`.
2. On the first run only, `config.yaml` opens in Notepad. Specify the folders containing the SQLite databases under `source_dirs`, then save the file.
3. Everything else is automatic (Python check → virtual environment setup → PyYAML installation → initialization → background operation in a minimized window).
4. Repeat the same steps on each PC. Make sure `shared_dir` points to the same OneDrive folder on every PC.

To launch MeshFox automatically at login, run `autostart_on.bat`. To disable automatic startup, run `autostart_off.bat`.

To stop MeshFox, close the minimized window.

## How It Works

- The working database (`%LOCALAPPDATA%\MeshFox\sync.db`) is stored outside OneDrive.
- Source SQLite databases are opened in read-only mode. All tables are imported from snapshots into a `records` table.
  - The primary key is used as the record key (or `rowid` if no primary key exists). Insertions, updates, and deletions are detected.
  - Virtual tables such as FTS5 are excluded.
- The `records` table is converted into a cr-sqlite CRR. Only changes made by the local device are appended to `shared_dir\changes-<device-name>-<ID>.jsonl`.
- JSONL files from other devices are read and their changes are applied to `crsql_changes`. Since each device writes to a separate file, OneDrive file conflicts are avoided.
- When a change file exceeds `compact_threshold_mb`, it is rebuilt using only the current state.

## Viewing the Results

The merged data is stored in the `records` table of `sync.db` with the following columns: `device`, `src`, `tbl`, `rowkey`, and `data` (JSON).

```bat
.venv\Scripts\python meshfox.py status
.venv\Scripts\python meshfox.py dump --out merged.jsonl
.venv\Scripts\python meshfox.py once      # Run synchronization once
```

Logs are stored at `%LOCALAPPDATA%\MeshFox\sync.log`.

## Notes

- Set `shared_dir` to **Always keep on this device** in OneDrive.
- The Windows v0.16.3 cr-sqlite DLL is included in the `vendor\` directory (MIT license). The python.org distribution of Python is recommended because it supports loading extensions.
- Set a unique `device_name` for each PC.
- The SQLite schema is not fixed. All columns are stored together as JSON in `data`.
