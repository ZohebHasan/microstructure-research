#!/bin/bash
# Runbook script for the 9:30 ET live test.
# Run this ON THE SERVER after market open.

set -e

if [ "$1" = "" ]; then
  echo "Usage: $0 {pre-flight|enable|entry OSI BID ASK|state|exit OSI BID ASK ENTRY|disable}"
  echo ""
  echo "Workflow:"
  echo "  1. $0 pre-flight       # find cheap OTM strike"
  echo "  2. $0 enable           # set env + restart"
  echo "  3. $0 entry <osi> <bid> <ask>"
  echo "  4. $0 state            # inspect"
  echo "  5. $0 exit <osi> <bid> <ask> <entry_price>"
  echo "  6. $0 disable          # unset env + restart"
  exit 1
fi

ACTION=$1
shift

COOKIE_JAR=/tmp/mh_live_test_cookie

case "$ACTION" in
  pre-flight)
    cd ~/mostafaHasan && source venv/bin/activate
    python3 scripts/find_cheap_otm.py
    ;;
  enable)
    echo "Enabling MH_ALLOW_LIVE_TEST + restarting service..."
    # Add to systemd environment
    sudo systemctl set-environment MH_ALLOW_LIVE_TEST=1
    sudo systemctl restart trading-server
    sleep 10
    echo "Done. Verify with: $0 state"
    ;;
  entry)
    OSI=$1
    BID=$2
    ASK=$3
    if [ -z "$OSI" ] || [ -z "$BID" ] || [ -z "$ASK" ]; then
      echo "ERROR: need osi bid ask"
      exit 1
    fi
    echo "Submitting live-test ENTRY..."
    echo "  OSI: $OSI"
    echo "  Bid: $BID  Ask: $ASK"
    # NOTE: the server-side endpoint runs against the live IBKR.
    # Authenticate via session cookie (operator must have logged in
    # via the UI to /login first, and saved the cookie).
    curl -s -X POST http://localhost:8000/api/admin/live-test-entry \
      -H "Content-Type: application/json" \
      -b "$COOKIE_JAR" \
      -d "{\"osi_symbol\":\"$OSI\",\"bid\":$BID,\"ask\":$ASK,\"qty\":1}" | python3 -m json.tool
    ;;
  state)
    curl -s http://localhost:8000/api/admin/live-test-state \
      -b "$COOKIE_JAR" | python3 -m json.tool
    ;;
  exit)
    OSI=$1
    BID=$2
    ASK=$3
    ENTRY=$4
    if [ -z "$OSI" ] || [ -z "$BID" ] || [ -z "$ASK" ]; then
      echo "ERROR: need osi bid ask [entry_price]"
      exit 1
    fi
    if [ -z "$ENTRY" ]; then ENTRY=0; fi
    echo "Submitting live-test EXIT..."
    curl -s -X POST http://localhost:8000/api/admin/live-test-exit \
      -H "Content-Type: application/json" \
      -b "$COOKIE_JAR" \
      -d "{\"osi_symbol\":\"$OSI\",\"bid\":$BID,\"ask\":$ASK,\"entry_price\":$ENTRY}" | python3 -m json.tool
    ;;
  disable)
    echo "Disabling MH_ALLOW_LIVE_TEST + restarting service..."
    sudo systemctl unset-environment MH_ALLOW_LIVE_TEST
    sudo systemctl restart trading-server
    sleep 10
    echo "Done."
    ;;
  *)
    echo "unknown action: $ACTION"
    exit 1
    ;;
esac
