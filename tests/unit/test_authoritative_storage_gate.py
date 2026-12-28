from __future__ import annotations


from firecrawl_skill.research_store.fsearch_service import build_parser


def test_fsearch_parser_does_not_register_removed_replay_flags():
    option_strings = {
        option for action in build_parser()._actions for option in action.option_strings
    }
    assert "--reuse-search" not in option_strings
    assert "--scrape-ranks" not in option_strings
