#!/bin/sh

if ./update.sh; then
    echo "vds_sync installed"
else
    echo "vds_sync NOT installed"
    exit 1
fi
