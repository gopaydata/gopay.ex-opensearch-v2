
# OpenSearch Extractor

OpenSearch is a search engine based on the Lucene library. It provides a distributed, multitenant-capable full-text search engine with an HTTP web interface and schema-free JSON documents.

The component allows to download data from indexes in an OpenSearch engine directly to Keboola without complicated setup.

**Table of contents:**  
  
[TOC]

# Notes on functionality

The extractor utilizes OpenSearch [Search API](https://opensearch.org/docs/latest/api-reference/search/) to download the data from an index. Users are able to define their own request by specifying a JSON request body, which will be appended to a request. For all allowed request body specifications, please refer to [Request Body in Search API](https://opensearch.org/docs/latest/api-reference/search/#request-body) documentation.

In addition to extracting individual documents, the component can optionally create a second output table with the number of documents in the selected index grouped by calendar day. This table can be used to verify that a downstream extraction contains the expected number of source records.

For large time ranges, the component can optionally download data in several parallel processes (see [Parallel Extraction](#parallel-extraction-parallel)). Each downloaded time window is then verified against the exact document count in OpenSearch. Parallel extraction is disabled by default – existing configurations work exactly as before.

# Configuration

The sample `/data` folder can be found in the [component's repository](https://github.com/gopaydata/gopay.ex-opensearch-v2/blob/main/component_config/sample-config/). The [config.json](https://github.com/gopaydata/gopay.ex-opensearch-v2/blob/main/component_config/sample-config/out/config.json) file represents the configuration, that should be passed to the component in order for the component to run successfully.

In Keboola, the component is set up as a row-based component and thus certain parameters (SSH & DB settings) have to be configured only once, while index specific settings can be configured for each index separately.

### Database (`db`) settings

The database host and port need to be provided to correctly connect to the engine and download index data.

Required parameters are:

- **Hostname** (`db.hostname`) - specifies the IP address or URL at which the database is located. NOTE: If you are using SSH tunnel with automatic port forwarding, you can use `localhost` as the hostname.
- **Port** (`db.port`) - specifies the accompanying port to the hostname.

The correct JSON specification of the database settings then takes the following form.

```json
{
  "db": {
      "hostname": "localhost",
      "port": 8080
    }
}
```

## Authentication methods

OpenSearch extractor currently supports following authentication methods:
- **No auth**
- **Basic** - Username + password combination
- **API key**
- **SSH + Any method mentioned above** - You can use connection over SSH tunnel and any of the above-mentioned methods.

**note:** You also have to specify the `scheme` parameter, which can be either `http` or `https`.

### SSH (`ssh`) settings

Connection to the OpenSearch instance via an SSH server is supported by the extractor.

Required parameters for SSH section of the configuration are:

- **SSH Hostname** - SSH host, to which a connection shall be made. 
- **SSH Port**
- **SSH Username**  - A user, which will be used for SSH authentication.
- **SSH Private Key** - An SSH private key in RSA format.

The final SSH configuration should then look like the one below.

```json
  "ssh_options": {
    "enabled": true,
    "keys": {
      "public": "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAACAQCn4a...== dominik_novotny@keboola.com",
      "#private": "-----BEGIN OPENSSH PRIVATE KEY-----\nxxxxxxxx\n-----END OPENSSH PRIVATE KEY-----"
    },
    "sshHost": "66.66.66.142",
    "user": "dominik_novotny_keboola_com",
    "sshPort": 22
  }
```

*Note:* If you're using a predefined JSON configuration schema, the new lines in SSH private key will be automatically replaced by `\n`. However, if you're using the raw JSON to configure the component, you need to escape all new lines by `\n`, in order to inject the private key into the configuration properly.

*Note:* For local bind port, the port of target database will be used.


## Row (index) configuration

Index configuration is tied to a specific index you'd like to download. Users are able to configure the extraction according to their needs by specifying a request body, which will be sent along with the request.

### Index Name (`index_name`)

The `index_name` parameter specifies the name of the index in an OpenSearch index, which will be downloaded. [Search API](https://opensearch.org/docs/latest/api-reference/search/) is utilized to download all data from an index.

### Request Body (`request_body`)

In `request_body`, users are able to specify their custom JSON request body, which will be sent along with a request. For a list of all available attributes, which can be specified in the request body, please see [Request Body in Search API](https://opensearch.org/docs/latest/api-reference/search/#request-body) documentation.

It's also possible to specify `size` and `scroll` parameters, to control size of the returned page and length of its availability. If `size` or `scroll` are not specified, default values are used for either of the parameters.

An example of specifying a request body may be shown by using the `_source` parameter to only extract requested fields. The request body would then take the following form:

```json
{
    "_source": [
        "_id",
        "_index",
        "_score",
        "_type",
        "click.clicked_at",
        "click.result.display_text",
        "click.result.serp_position",
        "click.result.uri",
        "event",
        "market",
        "offset",
        "query.current_value",
        "query.entered_at",
        "serp.displayed_at",
        "session_id",
        "user_hash"
    ]
}
```

### Progress Log Interval (`progress_log_every`)

The component logs the number of downloaded documents after every N documents (both in standard and parallel mode). `0` turns the progress messages off. The default value is `100000`; earlier versions logged after every 1000 documents.

### Output Table Name (`storage_table`)

Name of the output table, under which the downloaded index will be stored in Keboola storage.

### Primary Keys (`primary_keys`)

An array of columns, specifying a primary key for the storage table inside Keboola.

### Load Type (`incremental`)

Specifies, whether to use incremental load (`true`) or full load (`false`).

### Daily Document Counts (`daily_counts`)

The component can optionally run a separate OpenSearch aggregation and create an audit table containing the number of documents per calendar day. The main document extraction continues to work in the same way regardless of whether this feature is enabled.

The following row configuration options are available:

- **Create Daily Count Table** (`daily_counts.enabled`) - enables or disables the additional daily count output. The default value is `false`.
- **Number of Days** (`daily_counts.days`) - number of completed calendar days to recalculate. The default value is `30`.
- **Daily Count Output Table** (`daily_counts.storage_table`) - name of the additional output table. The UI pre-fills `ex-opensearch-daily-count`; if the parameter is missing, `<output table>-daily-count` is used.
- **Timestamp Field** (`daily_counts.timestamp_field`) - date field used for grouping. The default value is `@timestamp`.
- **Time Zone** (`daily_counts.time_zone`) - time zone defining calendar days. The default value is `Europe/Prague`.
- **Include Current Day** (`daily_counts.include_current_day`) - include today's incomplete day. The default value is `false`.
- **Incremental** (`daily_counts.incremental`) - load the audit table incrementally. The default value is `true` (JSON only).
- **Fail on Incomplete Result** (`daily_counts.fail_on_incomplete_result`) - fail the job if the count query times out or a shard fails. The default value is `true`.

Example configuration:

```json
{
  "index_name": "gw-events-prod",
  "storage_table": "ex-opensearch-result",
  "daily_counts": {
    "enabled": true,
    "days": 30,
    "storage_table": "ex-opensearch-daily-count"
  }
}
```

By default, the aggregation uses the `@timestamp` field, the `Europe/Prague` time zone, and only completed calendar days. The current incomplete day is therefore not included. For example, when the component runs on September 15 with `days` set to `30`, it calculates August 16 through September 14.

The audit output contains one row per index and day:

| Column | Description |
|---|---|
| `index_name` | OpenSearch index used for the aggregation. |
| `log_date` | Calendar date in the configured time zone. |
| `source_document_count` | Number of OpenSearch documents for the given day. |
| `updated_at_prague` | Timestamp when the count was calculated, in the Prague time zone. |

The output is loaded incrementally with `index_name` and `log_date` as its primary key. Repeated runs therefore update the same days instead of creating duplicate rows. Recalculating a rolling window also captures documents that arrived in OpenSearch late.

Before writing the audit table, the component verifies that the OpenSearch query did not time out and that no shard failed. An incomplete result causes the job to fail, preventing a partial count from being stored as if it were complete.

**Important:** Daily counts are calculated by a separate query over the selected index and timestamp range. Additional filters defined in the main `request_body` are not applied to the daily count query. The audit table is directly comparable with the main extraction only when both represent the same set of documents.

### Parallel Extraction (`parallel`)

Downloads the time range defined in `request_body` in several parallel processes. The range is split into time windows (`window_minutes`); each process downloads whole windows using a standard scroll, and the main process writes all documents into the output.

**Default behaviour is unchanged:** without the `parallel` section, or with `workers` set to `1`, the component uses the original single-process extraction. Existing configurations and downstream transformations are not affected.

With parallel extraction enabled, the output is still **one table with the same name, header and manifest** as without it, so it is loaded into Storage the same way.

**Requirements**

- `request_body` must contain a range filter on `@timestamp`: either absolute dates (e.g. `"gte": "2026-10-01T00:00:00", "lt": "2026-10-06T00:00:00"`) or relative date math based on `now` (e.g. `"gte": "now-25h", "lte": "now"`, `now-1d/d`; units `y M w d h m s`, rounding `/d`, `/h` …). Relative values are converted to fixed dates **once at the start of the job** in the range's `time_zone` (UTC if not set) and logged (`Relative range resolved: …`), so all windows and the count check use exactly the same range. For absolute ranges, using `lt` (not `lte`) for the end is recommended, so consecutive runs do not overlap.
- Output columns must be known before the download. They are taken from the state file (columns of previous runs), the optional `columns` list and a sample of documents (`sample_size`). Limiting fields with `_source` makes the columns stable.

**Parameters**

| Parameter | Default | Description |
|---|---|---|
| `workers` | `1` | Number of parallel processes. `1` = parallel extraction disabled. Recommended 2–4 in Keboola. |
| `window_minutes` | `60` | Length of one time window. Smaller windows balance the load better. |
| `backend` | `auto` | `auto` = threads in Keboola, processes locally; `thread` = all downloads in one Python process (low memory); `process` = separate processes (each ~50–70 MB). |
| `verify_counts` | `true` | After each window, compare the number of downloaded documents with the exact number of documents in the scroll snapshot (same filter, same moment). Documents arriving during the run (ranges up to `now`) do not cause a false mismatch. |
| `fail_on_count_mismatch` | `true` | Fail the job if a window does not match, so incomplete data are not loaded as a successful run. The log lists the windows to download again. |
| `on_new_columns` | `fail` | A column not known before the download: `fail` = the job fails and the column is saved to the state (the next run includes it); `ignore` = the column is skipped with a warning. |
| `columns` | – | Optional list of output columns known in advance (flattened names). |
| `sample_size` | `1000` | Number of documents read before the download to determine columns. |
| `timeout_seconds` | `30` | HTTP timeout of the parallel processes. |
| `http_compress` | `false` | Compress responses from OpenSearch. |

Example:

```json
{
  "index_name": "gw-events-prod",
  "storage_table": "ex-opensearch-result",
  "request_body": {
    "size": 10000,
    "_source": {"includes": ["@timestamp", "trace.id", "event.action"]},
    "query": {"bool": {"filter": [{"range": {"@timestamp": {
      "gte": "2026-10-01T00:00:00", "lt": "2026-10-06T00:00:00",
      "time_zone": "Europe/Prague"}}}]}}
  },
  "parallel": {
    "workers": 4,
    "window_minutes": 60
  }
}
```

**Memory:** in Keboola (default `auto` → `thread`) all downloads run in one Python process, so memory usage is close to the standard mode: each download holds one page of documents (`size` in `request_body`) plus a small write buffer. Memory grows with `workers × size`, not with the amount of data. With the default 256 MB limit, keep `size` around 1000–2000 and `workers` 2–4. The `process` backend needs ~50–70 MB per process and does not fit into 256 MB with more than one or two workers. Progress messages include the current memory usage.

At the end of the run, the log contains a per-day summary of the count check (expected vs. downloaded documents).

#### Local-only options

The following options are intended for running the component locally and are not shown in the UI:

| Parameter | Default | Description |
|---|---|---|
| `max_part_bytes` | `0` | `0` = one output file. A value > 0 writes a folder with parts of at most this size (a sliced table; Keboola upload limit is 2 048 000 000 bytes per file). |
| `part_headers` | `false` | Header in every part (only with `max_part_bytes` > 0; must stay `false` for a sliced table loaded by Keboola). |
| `date_suffix` | `false` | Append `_YYYYMMDD-YYYYMMDD` (from the query range) to the output name. Ignored when running in Keboola. |

When running locally, a per-day count check is also saved next to the output as `<output>.check.csv`.

## Development

If required, change local data folder (the `CUSTOM_FOLDER` placeholder) path to your custom path in the docker-compose file:

```yaml
    volumes:
      - ./:/code
      - ./CUSTOM_FOLDER:/data
```

Clone this repository, init the workspace and run the component with following command:

```
git clone https://github.com/gopaydata/gopay.ex-opensearch-v2.git my-new-component
cd my-new-component
docker-compose build
docker-compose run --rm dev
```

Run the test suite and lint check using this command:

```
docker-compose run --rm test
```

# Integration

For information about deployment and integration with KBC, please refer to the [deployment section of developers documentation](https://developers.keboola.com/extend/component/deployment/)
