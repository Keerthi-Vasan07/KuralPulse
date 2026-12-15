#!/usr/bin/env sh
# Start KuralPulse. Needs Python 3.9+ and nothing else.
cd "$(dirname "$0")" && exec python3 -m kuralpulse serve "$@"
