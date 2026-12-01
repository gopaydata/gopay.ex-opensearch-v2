
# OpenSearch Extractor

OpenSearch is a search engine based on the Lucene library. It provides a distributed, multitenant-capable full-text search engine with an HTTP web interface and schema-free JSON documents.

The component allows to download data from indexes in an OpenSearch engine directly to Keboola without complicated setup.

# Notes on functionality

The extractor utilizes OpenSearch [Search API](https://opensearch.org/docs/latest/api-reference/search/) to download the data from an index. Users are able to define their own request by specifying a JSON request body, which will be appended to a request. For all allowed request body specifications, please refer to [Request Body in Search API](https://opensearch.org/docs/latest/api-reference/search/#request-body) documentation.

Main features:

- **Custom queries** – any OpenSearch query in JSON, e.g. a time range and a list of fields (`_source`).
- **Connection options** – no authentication, Basic or API key, optionally over an SSH tunnel.
- **Parallel extraction (optional)** – the time range of the query is split into windows that are downloaded by several processes at once. Large ranges are downloaded several times faster; the output is still one table with the same structure. Disabled by default – without it the component works exactly as before.
- **Document count verification (optional, with parallel extraction)** – every downloaded window is compared with the exact document count in OpenSearch. A mismatch fails the job, so incomplete data are never loaded as a successful run.
- **Daily document counts (optional)** – a second table with the number of documents per calendar day, usable to audit downstream data.
