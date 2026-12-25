#!/bin/sh

[ -f /usr/data/zmod/zmod/.shell/0.sh ] && source /usr/data/zmod/zmod/.shell/0.sh

if [ -f /ZMOD ]; then
    /usr/data/zmod/zmod/.shell/zremote.sh ${MOD_CONF}/mod_data/plugins/vds_sync/uninstall.sh
    exit 0
fi

rm -f /usr/data/zmod/klipper/klippy/extras/vds_sync.py /usr/prog/klipper/klippy/extras/vds_sync.py /opt/klipper/klippy/extras/vds_sync.py

echo "vds_sync uninstalled"
