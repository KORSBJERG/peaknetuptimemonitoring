# Run PeakNet in Coolify

Create a separate application from the PeakNet GitHub repository on branch `main`. Choose **Docker Compose** and set the Compose file to `/compose.coolify.yaml`. The service is `peaknet` on internal port `8000`. Its database lives in the persistent `/data` mount.

Set `PEAKNET_ALLOWED_HOST` to the exact dashboard hostname without scheme or port. For the first test, choose a separate hostname from the existing Workers site, and restrict access to operators using a private route or Cloudflare Access before routing requests. Keep the service port internal and use Coolify's proxy or the protected tunnel for ingress.

## Load the imported data

For monitor settings only, open the dashboard, confirm **Engine online**, and use **Import CSV**. PeakNet starts checking active monitors when the import completes.

To include imported incident and response-time history, upload the private SQLite snapshot to a directory on the Coolify host **before the first deploy**. Name the file `peaknet.sqlite`, set the directory and file ownership to UID and GID `10001`, and set `PEAKNET_DATA_DIR` to that absolute directory path. Keep the directory private. An existing PeakNet installation should keep a backup of its existing database before switching data directories.

## Verify the deployment

Confirm the dashboard shows **Engine online** and the expected monitor count. Run a check against one HTTP endpoint and a known-good ICMP target reachable from the Coolify host. Once those checks work, move the production hostname from its Worker binding to the protected Coolify endpoint and update `PEAKNET_ALLOWED_HOST`.
