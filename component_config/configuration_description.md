The sample `/data` folder can be found in the [component's repository](https://github.com/gopaydata/gopay.ex-opensearch-v2/blob/main/component_config/sample-config/). The [config.json](https://github.com/gopaydata/gopay.ex-opensearch-v2/blob/main/component_config/sample-config/out/config.json) file represents the configuration, that should be passed to the component in order for the component to run successfully.

In Keboola, the component is set up as a row-based component and thus certain parameters (database, authentication & SSH settings) have to be configured only once, while index specific settings can be configured for each index separately.

## Database, Authentication and SSH Settings

### Database (`db`) settings

The database host and port need to be provided to correctly connect to the engine and download index data.

Required parameters are:

- **Hostname** (`db.hostname`) - specifies the IP address or URL at which the database is located;
- **Port** (`db.port`) - specifies the accompanying port to the hostname.

```json
{
  "db": {
      "hostname": "127.0.0.1",
      "port": 8080
    }
}
```

### Authentication (`authentication`) and scheme (`scheme`)

Supported authentication types (`authentication.auth_type`):

- **No Authentication** (`no_auth`);
- **Basic** (`basic`) - `authentication.username` and `authentication.#password`;
- **API key** (`api_key`) - `authentication.api_key_id` and `authentication.#api_key`.

The `scheme` parameter specifies whether `http` or `https` is used.

### SSH (`ssh_options`) settings

Connection to the OpenSearch instance via an SSH tunnel is optional and can be combined with any authentication type.

Parameters of the SSH section:

- **Enabled** (`ssh_options.enabled`) - turns the SSH tunnel on;
- **SSH Host** (`ssh_options.sshHost`) and **SSH Port** (`ssh_options.sshPort`);
- **SSH Username** (`ssh_options.user`);
- **SSH Private Key** (`ssh_options.keys.#private`) - an SSH private key in RSA format.

```json
{
  "ssh_options": {
    "enabled": true,
    "keys": {
      "public": "ssh-rsa AAAA...",
      "#private": "-----BEGIN RSA PRIVATE KEY-----\nENCRYPTED\nSSH\nKEY\n-----END RSA PRIVATE KEY-----"
    },
    "sshHost": "ssh-host-url.cz",
    "user": "user-ssh",
    "sshPort": 22
  }
}
```

*Note:* If you're using a predefined JSON configuration schema, the new lines in SSH private key will be automatically replaced by `\n`. However, if you're using the raw JSON to configure the component, you need to escape all new lines by `\n`, in order to inject the private key into the configuration properly.

## Row (index) configuration

Index configuration is tied to a specific index you'd like to download. The extraction can be fully customized using the following parameters:

### Index Name (`index_name`)

Specifies the name of the index to be downloaded from the OpenSearch instance.

### Query (`request_body`) *(optional)*

Optional custom OpenSearch query in JSON format. You can omit the `size` attribute here — the component will automatically handle it to optimize memory usage (defaults to 1000 documents per batch).

### Query Size (`size`) *(optional)*

Specifies the maximum number of documents per batch if not specified directly in the query body. Default is `1000`.

### Scroll Batch Size (`scroll_size`) *(optional)*

Specifies how many documents to retrieve per scroll batch. Default is `1000`. This is useful for controlling memory usage when working with large datasets.

### Progress Log Interval (`progress_log_every`) *(optional)*

Logs the number of downloaded documents after every N documents. `0` turns the progress messages off. Default is `100000` (earlier versions logged after every 1000 documents).

### Time Window (Minutes) (`time_window_minutes`) *(optional)*

Specifies the default time window in minutes for a generated range query, if a custom query (`request_body`) is not provided. Default is `5` minutes.

### Daily Document Counts (`daily_counts`) *(optional)*

Creates a second output table with the number of documents per calendar day (`index_name`, `log_date`, `source_document_count`, `updated_at_prague`). Disabled by default.

- **Create Daily Count Table** (`daily_counts.enabled`) - default `false`;
- **Number of Days** (`daily_counts.days`) - completed calendar days to recalculate, default `30`;
- **Daily Count Output Table** (`daily_counts.storage_table`) - default `<output table>-daily-count`, the UI pre-fills `ex-opensearch-daily-count`;
- **Timestamp Field** (`daily_counts.timestamp_field`) - default `@timestamp`;
- **Time Zone** (`daily_counts.time_zone`) - default `Europe/Prague`;
- **Include Current Day** (`daily_counts.include_current_day`) - default `false`;
- **Fail on Incomplete Result** (`daily_counts.fail_on_incomplete_result`) - default `true`.

The daily counts are calculated over the whole index; additional filters from `request_body` are not applied.

### Parallel Extraction (`parallel`) *(optional)*

Splits the time range of the query into windows and downloads them in several processes at once. **With `workers` = 1 (default) or without the `parallel` section the component works exactly as before.** The output is one table with the same name and structure as without parallel extraction.

Requirements: `request_body` must contain a range filter on `@timestamp` – absolute dates (e.g. `"gte": "2026-10-01T00:00:00", "lt": "2026-10-06T00:00:00"`) or relative date math based on `now` (e.g. `"gte": "now-25h", "lte": "now"`, `now-1d/d`). Relative values are converted to fixed dates once at the start of the job (in the range's `time_zone`, UTC if not set), so all windows and the count check use the same range. The default query generated from `time_window_minutes` works as well.

- **Worker Processes** (`parallel.workers`) - number of parallel downloads, default `1` (disabled). Recommended 2–4 in Keboola;
- **Time Window per Task** (`parallel.window_minutes`) - length of one window, default `60`;
- **Parallel Backend** (`parallel.backend`) - `auto` (default: threads in Keboola, processes locally), `thread` or `process`. Threads share one Python process and fit into the Keboola memory limit; processes need ~50–70 MB each;
- **Verify Document Counts** (`parallel.verify_counts`) - compare each window with the exact OpenSearch count, default `true`;
- **Fail on Count Mismatch** (`parallel.fail_on_count_mismatch`) - fail the job on a mismatch, default `true`;
- **New Columns During Extraction** (`parallel.on_new_columns`) - `fail` (default) or `ignore`;
- **Fixed Columns** (`parallel.columns`) - optional list of output columns known in advance;
- **Column Sample Size** (`parallel.sample_size`) - documents read to determine columns, default `1000`;
- **Request Timeout** (`parallel.timeout_seconds`) - default `30`;
- **HTTP Compression** (`parallel.http_compress`) - default `false`.

```json
{
  "parallel": {
    "workers": 4,
    "window_minutes": 60
  }
}
```

### Output Table Name (`storage_table`)

Name of the output table under which the extracted data will be stored in Keboola Storage.

### Primary Keys (`primary_keys`)

An array of columns defining the primary key(s) of the output table.

### Load Type (`incremental`)

Specifies whether to use:
- **Incremental Load** (`true`): Appends only new or changed data.
- **Full Load** (`false`): Reloads the entire dataset.
