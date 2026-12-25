# extra-intermediates.pem

Additional intermediate CA certificates appended to the certifi bundle
when `linkchecker.py` runs (see `setup_ca_bundle()` in `linkchecker.py`).
The combined bundle is written to `.ca-bundle.pem` and used for TLS
verification, so that hosts which omit the intermediate from their TLS
handshake can still be checked.

## Contents

### SSL.com TLS Issuing RSA CA R1

- **File:** `extra-intermediates.pem`
- **Subject:** `C=US, O=SSL Corporation, CN=SSL.com TLS Issuing RSA CA R1`
- **Issuer:** `C=US, O=SSL Corporation, CN=SSL.com TLS RSA Root CA 2022`
  (this root is already in standard CA bundles, e.g. certifi)
- **Serial:** `26:B9:FF:E4:59:6F:A6:1E:1A:F2:1C:63:D6:72:74:8A`
- **Validity:** Oct 21 2022 – Oct 18 2032
- **SHA-256 fingerprint:**
  `BF:BC:39:E9:FA:2B:84:C9:A9:23:37:E2:34:4E:E2:38:1D:8D:3D:3A:E8:EA:75:EF:4E:48:E5:80:7E:D8:0C:69`
- **Source (AIA "CA Issuers" of affected leaf certs):**
  <http://cert.ssl.com/SSL.com-TLS-I-RSA-R1.cer>

**Why it is needed:** `web.ece.ucsb.edu` sends only its leaf certificate
(`CN=*.ece.ucsb.edu`) without this intermediate, so TLS verification
fails with `CERTIFICATE_VERIFY_FAILED` against a standard CA bundle.
The misconfiguration is on the server side; this file works around it
client-side until the server sends the full chain.

To add another intermediate, append its PEM block to
`extra-intermediates.pem` and document it here.
