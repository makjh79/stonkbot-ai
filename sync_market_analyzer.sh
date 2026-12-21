#!/bin/bash
set -e

# Mirror critical HTML files from repo to web root.
# Single source of truth: repo root index.html, market-analyzer.html, thinking.html.
# We first keep /opt/stonk-ai/website/ mirror in sync, then copy to web root.
for html in index.html market-analyzer.html thinking.html; do
    repo_file="/opt/stonk-ai/$html"
    website_file="/opt/stonk-ai/website/$html"
    web_file="/var/www/hedge-fund-website/$html"
    if [ -f "$repo_file" ]; then
        # Sync repo root -> website/ mirror
        cp -f "$repo_file" "$website_file"
        chown stonkai:stonkai "$website_file"
        chmod 0644 "$website_file"
        # Sync repo root -> web root
        cp -f "$repo_file" "$web_file"
        chown stonkai:stonkai "$web_file"
        chmod 0644 "$web_file"
    elif [ -f "$website_file" ]; then
        # Fallback: website/ -> web root only if repo root missing
        cp -f "$website_file" "$web_file"
        chown stonkai:stonkai "$web_file"
        chmod 0644 "$web_file"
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
