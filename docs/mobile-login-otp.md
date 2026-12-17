# Login OTP

Set `LOGIN_OTP_DELIVERY=sms` to send codes only to each user's account phone through
the configured `LOGIN_SMS_PROVIDER`. Use `email` to deliver codes only through
Django's email backend, or `both` (the default) to try both channels with the same
code. In `both` mode, login can continue if either provider accepts the code;
if SMS fails or the account has no valid mobile number, email is still attempted.
The response reports only the channels that accepted the code. No challenge is
issued if all selected channels fail, and a failed resend preserves the previous code.

For email delivery, configure `EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend`, `EMAIL_HOST`,
`EMAIL_PORT`, `EMAIL_USE_TLS`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, and
`DEFAULT_FROM_EMAIL` on the backend. Console, file, and dummy mail backends are
rejected for email OTP delivery. SMS-only login does not require email delivery.
Restart the backend after changing environment settings.

Apply migrations with `python manage.py migrate`. Login returns `otp_required`,
`challenge_id`, `delivery_channel: "email"`, a masked `email_hint`, `expires_in: 300`,
and `resend_after: 60`. For SMS, the response uses `delivery_channel: "sms"`
and a masked `phone_hint`. If both channels accept the code, `delivery_channel`
is `"both"` and both destination hints are returned.
Submit the six-digit code and challenge ID to the existing
`/avapharmacy/api/v1/auth/login/verify-otp/` endpoint to receive JWTs.

Codes expire after five minutes, allow five attempts, and are single-use.
Repeat email/password login after 60 seconds to resend. Resending invalidates
the previous code. Changing the account email or password invalidates the challenge.
Changing the phone number also invalidates a challenge delivered by SMS.
Accounts do not need a phone number for email OTP. SMS challenges issued before
this change are invalidated by the email binding.

`LOGIN_OTP_REQUIRED=False` preserves password-only login for staged rollout.
For `LOGIN_SMS_PROVIDER=bongasms`, configure BONGASMS_SEND_URL
(provider-confirmed HTTPS), BONGASMS_CLIENT_ID,
BONGASMS_API_KEY, BONGASMS_API_SECRET, and BONGASMS_SERVICE_ID.
Set BONGASMS_SEND_URL to the HTTPS endpoint supplied by your BongaSMS account.
The adapter sends form-encoded POST data with TLS certificate verification.
Provider reference: https://api.olivetreehub.com/sms/quicksms/sendsms
Alternatively, set `LOGIN_SMS_PROVIDER=twilio`, configure `TWILIO_ACCOUNT_SID`
and `TWILIO_AUTH_TOKEN`, and provide either `TWILIO_FROM_NUMBER` or
`TWILIO_MESSAGING_SERVICE_SID`.

Delivery failures are logged with the channel, provider/backend, and exception
type. Exception messages are omitted because providers may include credentials,
destinations, or login codes in them. Check the provider account and its logs for
rejected credentials, insufficient credits, or sender restrictions.

Production CAPTCHA requires the frontend public site key and matching backend secret.
