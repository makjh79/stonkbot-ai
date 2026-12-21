#!/bin/bash
set -e

# Mirror critical HTML files from repo to web root (single source of truth = repo)
for html in index.html market-analyzer.html thinking.html; do
    if [ -f "/opt/stonk-ai/website/$html" ]; then
        cp -f "/opt/stonk-ai/website/$html" "/var/www/hedge-fund-website/$html"
        chown stonkai:stonkai "/var/www/hedge-fund-website/$html"
        chmod 0644 "/var/www/hedge-fund-website/$html"
    elif [ -f "/opt/stonk-ai/$html" ]; then
        cp -f "/opt/stonk-ai/$html" "/var/www/hedge-fund-website/$html"
        chown stonkai:stonkai "/var/www/hedge-fund-website/$html"
        chmod 0644 "/var/www/hedge-fund-website/$html"
    fi
done

# Core radar files
for file in market_regime.json sector_conviction.json market_radar_history.json options_pc_history.json hy_oas_history.json; do
    if [ -f "/opt/stonk-ai/dm_paper/$file" ]; then
        cp -f "/opt/stonk-ai/dm_paper/$file" "/var/www/hedge-fund-website/dm_paper/$file"
        chown stonkai:stonkai "/var/www/hedge-fund-website/dm_paper/$file"
        chmod 0644 "/var/www/hedge-fund-website/dm_paper/$file"
    fi
done

# Sleeve / Bot state files needed by the website
for file in sleeve_rebalance_signal.json sleeve_state.json sleeve_equity.csv sleeve_watchlist.json sleeve_holdings.json sleeve_history.json rebalance_executions.json dm_state.json; do
    if [ -f "/opt/stonk-ai/dm_paper/$file" ]; then
        cp -f "/opt/stonk-ai/dm_paper/$file" "/var/www/hedge-fund-website/dm_paper/$file"
        chown stonkai:stonkai "/var/www/hedge-fund-website/dm_paper/$file"
        chmod 0644 "/var/www/hedge-fund-website/dm_paper/$file"
    fi
done

# Ticker -> company name map (lives at repo root; the site fetches ./company_names.json)
if [ -f "/opt/stonk-ai/company_names.json" ]; then
    cp -f "/opt/stonk-ai/company_names.json" "/var/www/hedge-fund-website/company_names.json"
    chown stonkai:stonkai "/var/www/hedge-fund-website/company_names.json"
    chmod 0644 "/var/www/hedge-fund-website/company_names.json"
fi
