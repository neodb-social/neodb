# Catalog Management

## Crawl links

```
neodb-manage cat [--save] <url>  # parse / save a supported link
neodb-manage crawl <url>  # crawl all recognizable links from a page
```
## Data Management

- `neodb-manage catalog integrity`: Check and fix integrity issues for merged and deleted items
  - Use `--fix` to automatically fix issues
  - Example: `neodb-manage catalog integrity --fix`

- `neodb-manage catalog purge`: Purge deleted items from the database
  - Use `--fix` to actually perform the deletion
  - Example: `neodb-manage catalog purge --fix`

- `neodb-manage catalog migrate`: Run specified migration scripts
  - Requires `--name` to specify which migration to run
  - Example: `neodb-manage catalog migrate --name merge_works`
  - Available migrations:
    - `merge_works`: Merge work items (2025-03-01)
    - `fix_deleted_edition`: Fix soft deleted edition items (2025-02-08)
    - `fix_bangumi`: Fix Bangumi-related items (2025-04-20)

## Search

- `neodb-manage catalog search`: Search items in the index
  - Use `--query` to specify the search query
  - Example: `neodb-manage catalog search --query "Harry Potter"`

- `neodb-manage catalog extsearch`: Search external sites
  - Use `--query` for search terms and `--category` to filter by category
  - Example: `neodb-manage catalog extsearch --query "Inception" --category movie`

## Index Management

- `neodb-manage catalog idx-info`: Show information about the search index
  - Example: `neodb-manage catalog idx-info`

- `neodb-manage catalog idx-init`: Check and create the index if it doesn't exist
  - Example: `neodb-manage catalog idx-init`

- `neodb-manage catalog idx-destroy`: Delete the entire search index
  - Requires confirmation or `--yes` flag
  - Example: `neodb-manage catalog idx-destroy --yes`

- `neodb-manage catalog idx-alt`: Update index schema (currently not implemented)

- `neodb-manage catalog idx-delete`: Delete all documents in the index
  - Example: `neodb-manage catalog idx-delete`

- `neodb-manage catalog idx-rebuild`: Rebuild the search index
  - Use `--batch-size` to specify how many items to process at once
  - Example: `neodb-manage catalog idx-rebuild --batch-size 500`

- `neodb-manage catalog idx-get`: View one document in the index
  - Requires `--url` to specify which item to retrieve
  - Example: `neodb-manage catalog idx-get --url "https://example.com/item/123"`

- `neodb-manage catalog idx-catchup`: Update the index for items edited in the last X hours
  - Requires `--hour`; `--batch-size` sets how many items are written at once
  - Also refreshes people credited on those items, and drops the docs of deleted and merged items
  - Example: `neodb-manage catalog idx-catchup --hour 24`

### Automatic index catch-up

An index write can be lost, for example when Typesense is down or a background job is dropped. The `CatalogIndexCatchup` cron job repairs this. It runs every hour at 10 minutes past the hour and does what `idx-catchup` does for the items edited since its last good run:

- A run starts where the last run stopped. After a run that reached the end, the next run also looks back an extra 10 minutes to catch items saved by late-committing transactions. The first run looks back 2 hours.
- A run checks that the index is available before it starts. After each batch of 200 items, it records its progress only if Typesense accepted all writes in the batch and the index is still available; otherwise it stops. The next run continues after the last good batch, so a Typesense outage heals after Typesense comes back. If the very first run cannot start, the job still records where it must start. A run that finds no saved progress, for example after the cache was cleared, logs a warning; run `idx-catchup` to cover the time before.
- If the doc of one item cannot be built, for example because of bad data, the job logs an error and skips that item, because a retry would fail the same way. It does not stop the run. After you fix the cause, run `idx-catchup` for the time since the error.
- To avoid adding load to a busy Typesense instance, the job waits 1 second between batches and does not retry a failed write immediately; the next run will retry it. A run writes at most 10,000 items, so a burst of edits is spread over several runs; the next run continues from where the last run stopped.
- The job looks back at most 7 days. After a longer outage, it logs a warning; run `idx-catchup` with a larger `--hour` to cover the earlier time.
- The job finds items by their edit time. The mark count and tags in an item's doc change when users mark or tag the item, which does not change the item's edit time. If such an update is lost, the job does not repair it; the next edit of the item, or `idx-rebuild`, does.

To disable the job, add `CatalogIndexCatchup` to `NEODB_DISABLE_CRON_JOBS`, or to "Disable cron jobs" in Site Settings > Advanced.

The [journal index](journal.md#index-management) has a similar job.
