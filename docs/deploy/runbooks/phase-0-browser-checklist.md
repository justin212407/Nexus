# Phase 0 browser checklist

## Purpose

This checklist covers the account actions that require a browser and the account owner.
The agent can drive the browser when the owner is present.
The agent must not enter payment details, one-time codes, or CAPTCHAs on the owner's behalf.

## What the user must provide or do

| Item | Why |
|---|---|
| Oracle account email and phone | Identity verification and one-time codes |
| Card for Oracle verification | Oracle requires it even for Always Free |
| Home region choice | Always Free resources must be created in the home region |
| Domain choice | EU.org name or GitHub Student Pack domain |
| EU.org handle or student verification | Domain registration |
| Cloudflare account access | DNS and optional proxy |
| Brevo or Resend account | Verification and reset email |
| DNS access for the base domain | SPF, DKIM, DMARC, wildcard |
| Approval for any terms of service | The owner must agree |

## Oracle

1. Open `https://www.oracle.com/cloud/free/`.
2. Select the correct country if prompted.
3. Start signup.
4. Enter the owner's real identity and contact details.
5. Complete phone and card verification with the owner present.
6. Choose the home region.
7. Create an Always Free A1 instance with Ubuntu 24.04.
8. Record the public IP and instance OCID in the operator notes, not in the repository.
9. Stop if Oracle asks for a paid resource or shows a non-zero estimate.

## Domain

### EU.org

1. Open `https://nic.eu.org/arf/`.
2. Create a contact handle.
3. Request the desired domain.
4. Wait for approval.
5. Delegate nameservers to Cloudflare if approved, or manage DNS at EU.org.
6. Record the domain and nameservers in the operator notes.

### GitHub Student Pack

1. Confirm student eligibility.
2. Open the Namecheap or Name.com student offer.
3. Register the free domain.
4. Move DNS to Cloudflare if possible.
5. Record the renewal date and price.

## Cloudflare

1. Add the domain as a zone.
2. Copy the assigned nameservers to the registrar or EU.org.
3. Wait for zone activation.
4. Create an A or AAAA record for the apex.
5. Create a wildcard A or AAAA record for `*.base`.
6. Add SPF, DKIM, and DMARC records for the email sender.
7. Decide whether to proxy. Proxying is optional for the first validation.

## Email

1. Create a Brevo or Resend account.
2. Verify the base domain.
3. Add the provider's SPF and DKIM records.
4. Add a DMARC policy, starting with monitoring.
5. Send a test message to a real inbox.
6. Confirm the message passes authentication and is not in spam.

## Safety rules

- Never paste a password, API key, card number, or one-time code into the repository.
- Never commit `.env`, `.local`, Cloudflare tokens, Coral credentials, or DNS API tokens.
- Use a password manager for generated credentials.
- Store the operator recovery key outside the repository.
- If a site asks for a payment method, stop and confirm with the owner.
- If a site presents a CAPTCHA or one-time code, hand control to the owner.

## Verification after each step

| Step | Evidence |
|---|---|
| Oracle instance | Public IP, shape, region, and a running state |
| Domain | `dig` output for apex and wildcard |
| TLS | `curl -I` output for apex, admin, and a tenant host |
| Email | Delivered message with SPF, DKIM, and DMARC pass |
| Cloudflare | Active zone and record list |
| Cost | Billing page shows $0 expected charges |
