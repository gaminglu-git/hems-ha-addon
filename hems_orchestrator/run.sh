#!/usr/bin/env bash
set -euo pipefail

mkdir -p /data/logs /data/db /data/models /tmp/hems_cache

# CPU-/RAM-Schutz (NFA-01) und Vermeidung von Warnspam:
# sklearn fragt beim ersten fit() via joblib/loky nach der Anzahl der
# physischen Kerne. In Alpine-Containern scheitert diese Lesung an /sys
# (0 physische Kerne) -> joblib/loky druckt einen Warnhinweis samt
# Traceback. Ein explizites OMP_NUM_THREADS bindet OpenMP dagegen an einen
# festen Wert, sodass die Kern-Ermittlung entfaellt (und der Speicher-/
# CPU-Verbrauch im Container deterministisch begrenzt bleibt).
export OMP_NUM_THREADS="${OMP_NUM_THREADS:-$(nproc 2>/dev/null || echo 1)}"

exec python3 -m hems.main
