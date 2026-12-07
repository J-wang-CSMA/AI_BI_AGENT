"""Run the same claims agent with content-free local tracing."""

from time import perf_counter

if __name__ == "__main__":
    started = perf_counter()
    from claims_bi.formal.cli import main

    main(started, traced=True)
