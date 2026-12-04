#!/bin/sh
# Build the Core image from a minimal context: mipod_core without tests or caches.
set -eu

script_dir=$(CDPATH= cd -P "$(dirname "$0")" && pwd)
project_root=$(CDPATH= cd -P "$script_dir/../.." && pwd)
package_dir="$project_root/mipod_core"

if [ -L "$package_dir" ] || [ ! -d "$package_dir" ]; then
    printf '%s\n' 'stage-build: mipod_core must be a real directory' >&2
    exit 1
fi
if find "$package_dir" -type l | grep -q .; then
    printf '%s\n' 'stage-build: refusing symlinks inside mipod_core' >&2
    exit 1
fi

umask 077
temporary_dir=$(mktemp -d "${TMPDIR:-/tmp}/misound-core-build.XXXXXX")
trap 'rm -rf "$temporary_dir"' 0
trap 'exit 1' HUP INT TERM

context_dir="$temporary_dir/context"
mkdir -p "$context_dir"
cp "$script_dir/Dockerfile" "$context_dir/Dockerfile"
cp -R "$package_dir" "$context_dir/mipod_core"
find "$context_dir/mipod_core" \( -name '__pycache__' -o -name 'test_*.py' \) -prune -exec rm -rf {} +

# Every file the server maps must be present before an image is produced.
python3 - "$context_dir" <<'PY'
import ast, pathlib, sys
root = pathlib.Path(sys.argv[1]) / "mipod_core"
tree = ast.parse((root / "http_server.py").read_text())
for node in ast.walk(tree):
    if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "_STATIC_ASSETS" for t in node.targets):
        missing = [v.elts[0].value for v in node.value.values
                   if isinstance(v, ast.Tuple) and not (root / "web" / v.elts[0].value).is_file()]
        if missing:
            sys.exit("stage-build: mapped web files missing: " + ", ".join(missing))
PY

docker build -t mipod-core:local "$context_dir"
