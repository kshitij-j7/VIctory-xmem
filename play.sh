#!/bin/bash
# One command to play, tracked. Run from anywhere:
#
#   ./play.sh                 play with tracking (the session monitor, light)
#   ./play.sh deep            play with deep diagnostics (more detail, a bit more cost)
#   ./play.sh off             play without tracking
#   ./play.sh report          the last session's report      (report -2: the one before)
#   ./play.sh sessions        all sessions
#   ./play.sh compare -1 -2   the last two sessions side by side
#   ./play.sh recover         finish sessions a freeze cut short (also done at every launch)
#   ./play.sh doctor          what this machine can measure, and advice
#
# Settings go after, as with run.sh:  ./play.sh CONSOLE=series-s VICTORY_OUTPUT=1280x720
# Sessions are kept in local/sessions/ (see tools/monitor/README.md).
here=$(dirname "$(readlink -f "$0")")
case "${1:-}" in
  deep) shift; exec "$here/run.sh" play MONITOR=deep "$@";;
  off) shift; exec "$here/run.sh" play MONITOR=0 "$@";;
  on|normal) shift; exec "$here/run.sh" play MONITOR=1 "$@";;
  report|sessions|compare|recover|clean|doctor|import) exec "$here/run.sh" "$@";;
  -h|--help|help) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 0;;
  *) exec "$here/run.sh" play "$@";;
esac
