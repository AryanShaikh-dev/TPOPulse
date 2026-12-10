"""Portal login and navigation selectors (verified from Chrome DevTools)."""

SEL_USER = 'input[autocomplete="username"]'
SEL_PASS = 'input[autocomplete="current-password"]'
SEL_SUBMIT = 'button.login-btn[type="submit"]'
SEL_MFA = '.mfa-verify-container .otp-input-wrapper input[maxlength="1"]'
SEL_MFA_SUBMIT = '.mfa-verify-container button.mfa-action-btn'
SEL_COMPANY_DASHBOARD = "a.sidebar-link[href='/company-dashboard']"

