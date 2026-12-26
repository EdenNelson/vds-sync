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
# The link is excluded from git, so the update manager does not see
# untracked files in the Klipper repo.
linked=0
for d in /usr/data/zmod/klipper /usr/prog/klipper /opt/klipper; do
    [ -L $d/klippy/extras/vds_sync.py ] || continue
    linked=1
    if [ -d $d/.git ]; then
        mkdir -p $d/.git/info
        if ! grep -qxF "/klippy/extras/vds_sync.py" $d/.git/info/exclude 2>/dev/null; then
            [ -s $d/.git/info/exclude ] && [ -n "$(tail -c1 $d/.git/info/exclude)" ] && echo >> $d/.git/info/exclude
            echo "/klippy/extras/vds_sync.py" >> $d/.git/info/exclude
        fi
    fi
done
[ $linked = 1 ] && exit 0
echo "vds_sync: no klippy/extras found, module not linked"
exit 1
