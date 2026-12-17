#!/usr/bin/env bash
# cold.sh REPO LABEL [days] : unbuffered copy of a state.db SNAPSHOT (pages not in the OS cache), then two scans:
# the first reads from disk, the second from the OS cache. Windows only (ucopy.py uses CopyFileExW).
# env: TS_SNAPSHOT=<snapshot dir holding state.db, made with sqlite's online backup; never the live Hermes file>
#      TS_SCRATCH=<scratch dir>   TS_NOW=<epoch the window ends at; default: newest message in the snapshot>
set -e
here=$(cd "$(dirname "$0")" && (pwd -W 2>/dev/null || pwd))  # a native path: Windows Python cannot open /c/...
[[ ${2:-} =~ ^[A-Za-z0-9._-]+$ && $2 != *..* ]] || { echo "LABEL must match [A-Za-z0-9._-]+ (it names a dir that is rm -rf'd)" >&2; exit 2; }
[[ ${3:-7} =~ ^[0-9]+$ ]] || { echo "days must be an integer" >&2; exit 2; }
src=${TS_SNAPSHOT:?set TS_SNAPSHOT}/state.db
dst=${TS_SCRATCH:?set TS_SCRATCH}/cold_$2
days=${3:-7}
rm -rf "$dst"; mkdir -p "$dst"
python -I "$here/ucopy.py" "$src" "$dst/state.db"
echo "== $2 days=$days (first: cold file; second: same file, now cached)"
export TS_NOW=${TS_NOW:-$(python -I -c "import sqlite3,sys;print(sqlite3.connect('file:'+sys.argv[1]+'?mode=ro',uri=True).execute('select max(timestamp) from messages').fetchone()[0])" "$src")}
python -X utf8 "$here/io_tools.py" "$1" "$dst" $days | tail -8
python -X utf8 "$here/io_tools.py" "$1" "$dst" $days | tail -1
rm -rf "$dst"
