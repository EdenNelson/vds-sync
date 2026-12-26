#!/bin/sh

[ -f /usr/data/zmod/zmod/.shell/0.sh ] && source /usr/data/zmod/zmod/.shell/0.sh

if [ -f /ZMOD ]; then
    /usr/data/zmod/zmod/.shell/zremote.sh ${MOD_CONF}/mod_data/plugins/vds_sync/update.sh
    exit 0
fi

rm -f /usr/data/zmod/klipper/klippy/extras/vds_sync.py /usr/prog/klipper/klippy/extras/vds_sync.py /opt/klipper/klippy/extras/vds_sync.py
[ -d /usr/data/zmod/klipper/klippy/extras ] && ln -s ${MOD_CONF}/mod_data/plugins/vds_sync/vds_sync.py /usr/data/zmod/klipper/klippy/extras
[ -d /usr/prog/klipper/klippy/extras ] && ln -s ${MOD_CONF}/mod_data/plugins/vds_sync/vds_sync.py /usr/prog/klipper/klippy/extras
[ -d /opt/klipper/klippy/extras ] && ln -s ${MOD_CONF}/mod_data/plugins/vds_sync/vds_sync.py /opt/klipper/klippy/extras
for d in /usr/data/zmod/klipper /usr/prog/klipper /opt/klipper; do
    [ -L $d/klippy/extras/vds_sync.py ] && exit 0
done
echo "vds_sync: no klippy/extras found, module not linked"
exit 1
