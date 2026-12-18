"""Step 09: the local voice loop. LFM3-Audio speech in and out, push-to-talk approval."""

# The bridge package imports its Moshi proxy, which imports this package back. Loading the
# bridge first gives that cycle one order, whichever module a process starts with.
import pedro_bridge  # noqa: F401
