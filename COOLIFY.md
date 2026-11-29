# Run PeakNet in Coolify

Create a separate application from the PeakNet GitHub repository on branch `main`. Choose **Docker Compose** and set the Compose file to `/compose.coolify.yaml`. The service is `peaknet` on internal port `8000`. Its database lives in the persistent `/data` mount.

Set `PEAKNET_ALLOWED_HOST` to the exact dashboard hostname without scheme or port. For the first test, choose a separate hostname from the existing Workers site, and restrict access to operators using a private route or Cloudflare Access before routing requests. Keep the service port internal and use Coolify's proxy or the protected tunnel for ingress.

## Load the imported data

For monitor settings only, open the dashboard, confirm **Engine online**, and use **Import CSV**. PeakNet starts checking active monitors when the import completes.

To include imported incident and response-time history, upload the private SQLite snapshot to a directory on the Coolify host **before the first deploy**. Name the file `peaknet.sqlite`, set the directory and file ownership to UID and GID `10001`, and set `PEAKNET_DATA_DIR` to that absolute directory path. Keep the directory private. An existing PeakNet installation should keep a backup of its existing database before switching data directories.

## Verify the deployment

Confirm the dashboard shows **Engine online** and the expected monitor count. The dashboard header and the `version` field in `/healthz` show the short commit from Coolify's `SOURCE_COMMIT` when available. If Coolify leaves it empty, PeakNet shows a `build-` identifier calculated from its files. Run a check against one HTTP endpoint and a known-good ICMP target reachable from the Coolify host. Once those checks work, move the production hostname from its Worker binding to the protected Coolify endpoint and update `PEAKNET_ALLOWED_HOST`.

## Enable outage and recovery emails

In SMTP2GO, verify the sender domain `peaknet.dk` or the sender address `monitor@peaknet.dk`. Create a dedicated API key with access to the **Email Send** endpoint. In the PeakNet application in Coolify, add these **Production** variables under **Environment Variables** and enable **Runtime**:

- `SMTP2GO_API_KEY` holds the API key. Keep it private, disable **Buildtime** if shown, and leave environment values hidden in logs.
- `PEAKNET_LOGIN_EMAIL` holds the one email address allowed to sign in. Set it to an inbox you control. The first sign-in uses a one-time code sent by SMTP2GO.
- `PEAKNET_ALERT_EMAIL` is an optional default recipient for older deployments. An address saved in PeakNet takes precedence.

Save and redeploy. PeakNet sends from `monitor@peaknet.dk` after two consecutive failures that open an incident, and sends a recovery email on the first successful check that closes it. The existing SQLite database keeps queued alerts across restarts. Failed deliveries are retried once a minute, up to five attempts. To verify delivery, use a test monitor you control and watch SMTP2GO's Activity report.

Open the dashboard over HTTPS, request a code for the configured sign-in email and enter the eight-digit code. Codes expire after ten minutes and can only be used once. After signing in, open **Admin → Email alerts** to edit the recipient. The recipient is saved in SQLite and takes effect without redeploying. Leave that field empty to stop alert emails while keeping passwordless sign-in available.

The **Admin** menu also imports and exports monitor settings as CSV, queues a check for all active monitors, and shows the latest check and email queue status.

## Share a monitor with a client

Sign in, open a monitor, and select **Share status → Create link**. Copy the `/s/…` link using your HTTPS dashboard hostname. It shows the selected monitor's name, status, latency, and outage history. The target address, private check messages, alert recipient, and admin actions are excluded. Anyone with the link can view it. Use **Revoke link** to disable it.

If Cloudflare Access or another gateway covers the entire hostname, it will also require clients to sign in. To allow link-only viewing, configure the gateway to allow just `/s/*`, `/api/s/*` and their shared static assets (`/app.js`, `/style.css`, and `/network-header.webp`). Keep the rest of the app protected.

## Advanced monitoring and reporting

Open a monitor and select **Manage monitor → Edit → Advanced monitor settings**. Assign a client group, schedule a maintenance window, adjust the network timeout and consecutive failure threshold, or override the workspace alert recipient. Maintenance skips checks and resumes them automatically. It leaves previously recorded incidents open until a successful check. Email routing changes apply to newly queued alerts.

HTTP monitors can require explicit status codes (for example `200,204,300-399`), follow redirects, and require case-sensitive text within the first 256 KiB of the response. Existing monitors default to 200–399, five seconds, two failures, and the workspace recipient.

Use the monitor list's group dropdown to filter by client. Each monitor's **Custom uptime report** uses retained live checks from the last 30 days. Its incident **Export CSV** includes the latest 50 displayed incidents, including available UptimeRobot history. These tools are available in the operator workspace.
