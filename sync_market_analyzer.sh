#!/bin/bash
set -e
for file in market_regime.json sector_conviction.json market_radar_history.json options_pc_history.json hy_oas_history.json; do
    if [ -f "/opt/stonk-ai/dm_paper/$file" ]; then
        cp -f "/opt/stonk-ai/dm_paper/$file" "/var/www/hedge-fund-website/dm_paper/$file"
        chown stonkai:stonkai "/var/www/hedge-fund-website/dm_paper/$file"
        chmod 0644 "/var/www/hedge-fund-website/dm_paper/$file"
    fi
done
