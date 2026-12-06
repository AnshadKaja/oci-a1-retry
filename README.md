# oci-a1-retry

Retries launching one Oracle Cloud Always Free ARM instance (`VM.Standard.A1.Flex`, 2 OCPU / 12 GB)
until capacity is available. Runs on GitHub Actions every 6 hours (each run loops about every 2 minutes).
It never launches paid shapes and refuses to create a second instance with the same name.

No credentials are stored in this repo. They live in encrypted Actions secrets:
`OCI_USER`, `OCI_FINGERPRINT`, `OCI_TENANCY`, `OCI_REGION`, `OCI_PRIVATE_KEY`, `SSH_PUBLIC_KEY`.
IP addresses are masked in the public run log.

When it succeeds, the run is marked failed on purpose (so GitHub emails you) and the workflow disables itself.
