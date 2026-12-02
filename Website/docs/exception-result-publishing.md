# Exception result publishing and downloads

Last updated: 2026-11-22

This setting controls the results of exception jobs started from the website,
including jobs selected together in the File Upload / one-click pipeline.

```env
PUBLISH_EXCEPTION_RESULTS=0
```

The setting has a server-wide effect. It does not need to be changed for each
plaza or query.

## What each setting does

| Value | Result output | Metrics tables |
|---|---|---|
| `0` | Keeps generated files on the website server | Not updated |
| `1` | Uploads generated files to Amazon S3 and keeps download metadata in the application database | Updated |

The setting does not control downloading source files from IDR or uploading
files to the website. IDR fetches and user uploads remain input operations.

## `PUBLISH_EXCEPTION_RESULTS=0`

Generated result files remain in the job workspace on the server, under the
program-specific `jobs/<process_name>/output` folder. One month of data is also
kept separately when required for a pipeline process.

The completed job's output can be listed and downloaded through the website
while the local job folder is available.

Local output has a retention window of 7 days. The worker writes a completion
stamp, and expired local job folders are then removed. Download required output
before the folder expires. The 7-day cleanup also removes the local job folder
and its `output` files.

This mode intentionally does **not** update the exception metrics tables.
Changing from `0` to `1` later does not publish an older local run
automatically; it applies to new jobs.

## `PUBLISH_EXCEPTION_RESULTS=1`

Generated result files are uploaded to the S3 bucket configured by
`AWS_S3_BUCKET_NAME`. The bucket region is configured by `AWS_REGION`.

Normal exception-program outputs use this S3 layout:

```text
Toll Analytics Dashboard Output/<plaza>/<filename>
```

For example, an E04 output name identifies the exception code, plaza, selected
month range, and run timestamp.

File Upload monthly inputs and the Full Exempt final workbook can use the
separate monthly layout:

```text
Toll Analytics Files/<plaza>/monthly/YYYY-MM/<slot>/<filename>
```

The application database records the S3 key and the generated S3 file URL.
The database is used to show which output files belong to a plaza, exception
type, and month.

In this mode the matching metrics destination is updated:

- Exceptions page jobs: `audit_exception_metrics` and
  `audit_exception_output_files`
- File Upload / one-click jobs:
  `pipeline_audit_exception_metrics` and
  `pipeline_audit_exception_output_files`

The local working copy may be removed after the S3 upload succeeds. It is a
temporary processing copy, not the permanent published result store.

## Can published files be downloaded later?

Yes. With `PUBLISH_EXCEPTION_RESULTS=1`, published output is intended to remain
downloadable through the website after the original job has finished.

Open the plaza's Exceptions or Audit view, select the correct month or whole
year, and use the **Download** or **Outputs** button. The output dialog reads
the output-file records and opens the file URL.

There is no fixed 7-day expiry for registered S3 outputs. They are intended to
remain in S3 until an administrator deletes or replaces the database/S3
records, or a bucket lifecycle or retention policy removes them. S3/AWS lifecycle
rules and database cleanup therefore determine the practical maximum retention.

For a local-only result with `PUBLISH_EXCEPTION_RESULTS=0`, the answer is
**not permanently**. It can be downloaded while the job's local 7-day folder
exists. After the folder is cleaned up, the file is no longer available through
the website.

Downloaded links that point to S3 are presigned where the route requires them.
They are temporary access links, but a new download link can be created from the
website while the S3 object still exists.

## Retention summary

| Item | Default behavior |
|---|---|
| Published S3 output | Protected as an audit/pipeline output; no application 7-day cleanup |
| Local result with publishing off | 7 days after job completion |
| Exception-job database record | 7-day job cleanup; output records are kept |
| Monthly File Upload input | 31 days |
| Permits and analytics database data | Managed by their own rules, not by this setting |

These periods can be changed only in the server cleanup configuration. S3 bucket
policy or lifecycle configuration can add another retention rule.

## Operational checks

Before deployment or a large run:

1. Confirm `PUBLISH_EXCEPTION_RESULTS` has the required value in
   `Website/backend/.env`.
2. For value `1`, confirm `AWS_S3_BUCKET_NAME`, `AWS_REGION`,
   `AWS_ACCESS_KEY_ID`, and `AWS_SECRET_ACCESS_KEY` are valid.
3. For value `0`, schedule downloads promptly within the 7-day window.
4. Verify the bucket and database output permissions by running one test job.
5. Rebuild/restart the backend after changing `.env` if the Compose deployment
   does not automatically recreate the container environment.
