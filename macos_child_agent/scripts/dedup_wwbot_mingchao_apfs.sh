#!/usr/bin/env bash
# APFS Copy-on-Write (clonefile) deduplication for Wuthering Waves (鸣潮) across dual macOS users.
#
# Why this is safe:
#   - Only clones `Data/Library/Client/Saved/Resources` (~74 GB of static game assets/paks).
#   - Never touches `LocalStorage`, `DeviceSaved`, `SaveGames`, `PSOReport`, or macOS preferences,
#     so both accounts keep 100% independent login tokens, graphics configs, and save states.
#   - Uses native APFS Copy-on-Write (`cp -Rc`), NOT symlinks or hardlinks: future game patches
#     in either account transparently copy only modified blocks with zero cross-account interference.
#
# Usage:
#   sudo bash dedup_wwbot_mingchao_apfs.sh --check
#   sudo bash dedup_wwbot_mingchao_apfs.sh --apply [--src-user michaeltan] [--dst-user wwbot]

set -euo pipefail

MODE="check"
SRC_USER="${SUDO_USER:-$(id -un)}"
DST_USER="wwbot"
BUNDLE_ID="com.kurogame.mingchao"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --check) MODE="check"; shift ;;
    --apply) MODE="apply"; shift ;;
    --src-user) SRC_USER="$2"; shift 2 ;;
    --dst-user) DST_USER="$2"; shift 2 ;;
    --bundle-id) BUNDLE_ID="$2"; shift 2 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

SRC_RES="/Users/${SRC_USER}/Library/Containers/${BUNDLE_ID}/Data/Library/Client/Saved/Resources"
DST_SAVED="/Users/${DST_USER}/Library/Containers/${BUNDLE_ID}/Data/Library/Client/Saved"
DST_RES="${DST_SAVED}/Resources"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Please run with sudo so both user containers can be inspected/cloned." >&2
  exit 1
fi

if [[ ! -d "$SRC_RES" ]]; then
  echo "Source Resources directory not found: $SRC_RES" >&2
  exit 1
fi

echo "=== APFS Disk Space (Before) ==="
df -h /

echo ""
echo "=== Container Resources Inspection ==="
du -sh "$SRC_RES"
if [[ -d "$DST_RES" ]]; then
  du -sh "$DST_RES"
  python3 - "$SRC_RES" "$DST_RES" <<'PY'
import fcntl, os, struct, sys
src_root, dst_root = sys.argv[1], sys.argv[2]
F_LOG2PHYS_EXT = 65
cands = []
for r, _, fs in os.walk(src_root):
    for f in fs:
        p = os.path.join(r, f)
        try:
            sz = os.path.getsize(p)
        except OSError:
            continue
        if sz >= 100 * 1024 * 1024:
            cands.append((sz, os.path.relpath(p, src_root)))
cands.sort(reverse=True)
shared = total = 0
for sz, rel in cands[:5]:
    sp, dp = os.path.join(src_root, rel), os.path.join(dst_root, rel)
    if not os.path.exists(dp):
        continue
    total += 1
    try:
        fds = os.open(sp, os.O_RDONLY)
        fdd = os.open(dp, os.O_RDONLY)
        so = struct.unpack("=Iqq", fcntl.fcntl(fds, F_LOG2PHYS_EXT, struct.pack("=Iqq", 0, 4096, 0)))[2]
        do = struct.unpack("=Iqq", fcntl.fcntl(fdd, F_LOG2PHYS_EXT, struct.pack("=Iqq", 0, 4096, 0)))[2]
        os.close(fds); os.close(fdd)
        same = (so == do and so > 0)
        if same:
            shared += 1
        print(f"  {rel} ({sz/1048576:.0f} MB): {'APFS CoW SHARED (0 extra bytes)' if same else 'DUPLICATE PHYSICAL COPY'}")
    except OSError as e:
        print(f"  {rel}: extent check failed ({e})")
if total > 0 and shared == total:
    print("RESULT: Largest pak files ALREADY share APFS physical extents (0 GB wasted — no cloning needed).")
elif total > 0:
    print(f"RESULT: {total - shared}/{total} large pak files are independent physical copies; --apply will reclaim SSD space.")
PY
else
  echo "Destination Resources not present yet: $DST_RES"
fi

if [[ "$MODE" == "check" ]]; then
  echo ""
  echo "Check complete (read-only). Run with --apply (after closing the game in both users) to clone via APFS CoW."
  exit 0
fi

# Safety guard: refuse to touch game assets while Wuthering Waves is running in either user.
if pgrep -x "Client-Mac-Shipping" >/dev/null 2>&1; then
  echo "ERROR: Client-Mac-Shipping (鸣潮) is currently running. Close the game first, then re-run --apply." >&2
  exit 1
fi

mkdir -p "$DST_SAVED"
DST_TMP="${DST_SAVED}/Resources.apfs_clone_tmp.$$"
DST_OLD="${DST_SAVED}/Resources.old_dedup.$$"

rm -rf "$DST_TMP"
echo ""
echo "Cloning $SRC_RES -> $DST_TMP using APFS Copy-on-Write (cp -Rc)..."
cp -Rc "$SRC_RES" "$DST_TMP"

echo "Fixing ownership to ${DST_USER}:staff..."
chown -R "${DST_USER}:staff" "$DST_TMP"

SRC_COUNT="$(find "$SRC_RES" -type f | wc -l | tr -d ' ')"
TMP_COUNT="$(find "$DST_TMP" -type f | wc -l | tr -d ' ')"
echo "Verified file count: src=${SRC_COUNT}, clone=${TMP_COUNT}"
if [[ "$SRC_COUNT" -ne "$TMP_COUNT" || "$TMP_COUNT" -eq 0 ]]; then
  echo "ERROR: File count mismatch! Aborting and removing temporary clone." >&2
  rm -rf "$DST_TMP"
  exit 1
fi

if [[ -d "$DST_RES" ]]; then
  mv "$DST_RES" "$DST_OLD"
fi
mv "$DST_TMP" "$DST_RES"

if [[ -d "$DST_OLD" ]]; then
  echo "Removing old duplicate directory $DST_OLD to reclaim SSD blocks..."
  rm -rf "$DST_OLD"
fi

echo ""
echo "=== APFS Disk Space (After) ==="
df -h /
echo "APFS CoW deduplication succeeded. Both users keep independent Saved/LocalStorage & Saved/DeviceSaved."
