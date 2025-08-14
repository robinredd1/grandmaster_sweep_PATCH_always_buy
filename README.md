
# PATCH — Always-Trade Mode

This build guarantees entries by accepting **any symbol with a price** (ignores previous-close/volume). If ranked movers are empty, it will still pick priced symbols so you can verify live orders.

- Still scans in **1000-symbol batches** with adaptive delay (2–10s).
- Keeps **trailing stop (3%)** and **time exit (7m)**.
- Use this to confirm everything works; then switch back to the stricter Grandmaster build.
