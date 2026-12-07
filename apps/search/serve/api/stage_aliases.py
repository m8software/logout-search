"""Stage versions that are declared answer-identical to an earlier one (warm-up, 2026-11-17).

A stage's code version is the hash of the source it can reach, and for a local module the hash of the WHOLE FILE. A change to how the engine
starts and loads (the page-id map kept in a mapped file, a read-through string dictionary, the channel index kept on disk, the IVF prefetch, the
start trace's hooks) moves those hashes although no answer changes; a version change makes the builder redo every stored part (a day of work on
300,000 answers). Here, each version the start-up work produced maps to the version it replaces: {stage: {new version: earlier version}}.

The claim behind every line is checked, not assumed: the same 2,036 names, the golden set and the eval sets through a release-2 engine and this
one give identical cards, lists and places (docs/internal/warmup-plan.md, "Proof"). An alias holds for exactly the hash it names: the next change
to anything a stage reaches gives a new version that is in no table, and so counts as a real change. Add a line only with that proof."""
# Engine cut cards-once + list-4s (2026-11-19): the lead and picture code moved out of the card stage into card_text.py
# (cards once; the lead rule with it), the card set, the intake off the store lock, the how-to block's
# cache and pooled connections, comments. No stage output changes apart from the card's lead, which is no longer the card
# stage's (it is the card set's, joined at serve): the 2,036-name compares in docs/internal/precompute-plan.md, "Cards once".
# Warm-yield on pool workers (2026-11-19): a warm request no longer sleeps inside a pool worker while a visitor is in flight (_in_pool
# in search_api.py). That changes when a warm request's lists run, never what they return: a request without a concurrent visitor runs
# the same lines as before, compared on 200 names old against new (commit message).
# A related article with no title is skipped (2026-11-27: related_results, which the base and the card stage reach): that moves the real version of
# those two stages and no other. The change only turns a request that raised (AttributeError on a title-less row, a 503) into one that answers: an
# answer that was ever stored was made from rows that all had a title, and for those related_results returns what it returned. The base and card versions
# the builder's image (965f2788) computes stand for the new code too, so the 301,050 stored answers keep their parts (proof: tests/unit/test-search-related-title-none.sh and the old-against-new comparison on indexhost).
ALIASES: dict = {
    "base": {"74b2aeaf04a6fcb3": "e2325b55033fdb9a", "93460e00dd408439": "e2325b55033fdb9a", "a760a54a7a8a8a9c": "e2325b55033fdb9a",
             "99fc8d5c707bca3a": "d8585c114003e8e2"},
    "card": {"d3842b16a8c46948": "671ccb86ceecf0b6", "c0207e74b07daba5": "0ef6288c8d99dea9"},
    "list": {"ffe5ed57d22e626d": "0f17c54fbb9ea39a", "490986031faa8a60": "0f17c54fbb9ea39a", "08831ad085a464c4": "0f17c54fbb9ea39a", "c026630617bb62ff": "0f17c54fbb9ea39a"},
    "local": {"b7c6b8d6b2830e88": "0addcc026a55cddc", "8e17a676e72f2ecb": "0addcc026a55cddc"},
    "place": {"c48a8bfc2551fb3d": "4d03ff72698b131c", "ded2c564b2df8a71": "4d03ff72698b131c"},
    "rest": {"672cd6f13db03b91": "0189e80d9f1f89be"},
}
