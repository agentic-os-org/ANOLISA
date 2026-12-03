set -euo pipefail
mkdir -p /evidence /usr/libexec/aw/providers/sec-core
if [ "$2" != native ]; then
  install /candidate/aw /usr/bin/aw
  install /candidate/aw-provider-sec-core /usr/libexec/aw/providers/sec-core/
fi
mkdir -p /run/fixture /opt/bridge/fixture /opt/pi/fixture /opt/overlay
chmod 700 /run/fixture
cp -r /case/. /opt/bridge/fixture/
cp /case/{query,cold-qoder,warm-wiring}.mjs /opt/qoder/
cp /case/pi-*.mjs /opt/pi/fixture/

for pkg in /candidate/*.tgz; do
  name=$(tar xOzf "$pkg" package/package.json | node -p "JSON.parse(require('fs').readFileSync(0)).name")
  mkdir -p "/opt/bridge/node_modules/$name"
  tar xzf "$pkg" --strip-components=1 -C "/opt/bridge/node_modules/$name"
done
for dir in /opt/pi /opt/qoder; do ln -s /opt/bridge/node_modules/@anolisa "$dir/node_modules/"; done
for wheel in /candidate/*.whl; do python3 -m zipfile -e "$wheel" /opt/overlay; done
echo /opt/overlay > /opt/hermes-venv/lib/python3.14/site-packages/aw.pth
if [ "$1" = hermes ]; then
  find /opt/hermes-venv -perm /022 ! -type l -exec chmod go-w {} +
fi
export AW_HERMES_PYTHON=/opt/hermes-venv/bin/python
export PATH="/opt/bridge/node_modules/.bin:/opt/hermes-venv/bin:$PATH"
exec /opt/hermes-venv/bin/python /case/probe.py "$@"
