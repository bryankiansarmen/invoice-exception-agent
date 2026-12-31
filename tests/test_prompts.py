from invoice_agent.prompts import TEXTS, text_hash

# Taken before the prompts moved here. Saved replies belong to these exact texts.
BEFORE = {
    "extract-invoice": "7e872f48d61390247827b1383d9d5e2c0f0f2185a9406bde7281a91db9751f3b",
    "read-whole-contract": "5de55ae9724f25544ccb5f1493e47370c7e658bc980cf18f112b04c076cace14",
    "search-contract": "c2be53dbf6016fede2e6104521f71884ab0c7eabbc230555796c7b013efa3b93",
}


def test_moving_the_prompts_changed_nothing():
    assert {name: text_hash(text) for name, text in TEXTS.items()} == BEFORE
