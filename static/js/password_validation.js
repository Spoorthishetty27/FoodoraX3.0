(function () {
  const SPECIAL_RE = /[!@#$%^&*()_+\-=\[\]{}|;:,.<>?]/;
  const FULL_RE = /^(?=.*[A-Z])(?=.*\d)(?=.*[!@#$%^&*()_+\-=\[\]{}|;:,.<>?])[A-Za-z\d!@#$%^&*()_+\-=\[\]{}|;:,.<>?]{8,15}$/;

  window.initStrictPasswordChecklist = function (options) {
    const pwInput = document.getElementById(options.passwordId || "password");
    const confirmInput = document.getElementById(options.confirmId || "confirm_password");
    const submitBtn = document.getElementById(options.submitId || "submit-btn");
    const alertBox = document.getElementById(options.alertId || "password-inline-alert");
    const formEl = document.getElementById(options.formId || "");
    if (!pwInput) return;

    const rules = {
      len: document.getElementById(options.ruleLenId || "pw-rule-len"),
      upper: document.getElementById(options.ruleUpperId || "pw-rule-upper"),
      digit: document.getElementById(options.ruleDigitId || "pw-rule-digit"),
      special: document.getElementById(options.ruleSpecialId || "pw-rule-special"),
      match: document.getElementById(options.ruleMatchId || "pw-rule-match"),
    };

    function setRuleState(el, passed, hasInput) {
      if (!el) return;
      el.classList.remove("is-valid", "is-invalid");
      const box = el.querySelector(".pw-check-icon");
      if (passed) {
        el.classList.add("is-valid");
        if (box) box.textContent = "[x]";
      } else {
        if (hasInput) el.classList.add("is-invalid");
        if (box) box.textContent = "[ ]";
      }
    }

    function evaluate() {
      const val = pwInput.value || "";
      const hasInput = val.length > 0;
      const lenOk = val.length >= 8 && val.length <= 15;
      const upperOk = /[A-Z]/.test(val);
      const digitOk = /\d/.test(val);
      const specialOk = SPECIAL_RE.test(val);
      const fullOk = FULL_RE.test(val);
      const confirmVal = confirmInput ? confirmInput.value : val;
      const matchOk = !confirmInput || (val.length > 0 && val === confirmVal);

      setRuleState(rules.len, lenOk, hasInput);
      setRuleState(rules.upper, upperOk, hasInput);
      setRuleState(rules.digit, digitOk, hasInput);
      setRuleState(rules.special, specialOk, hasInput);
      if (rules.match) {
        setRuleState(rules.match, matchOk, confirmVal.length > 0);
      }

      const allOk = fullOk && matchOk;
      if (submitBtn && options.controlSubmit !== false) {
        submitBtn.disabled = !allOk;
      }
      if (alertBox && allOk) {
        alertBox.style.display = "none";
      }
      return allOk;
    }

    pwInput.addEventListener("input", evaluate);
    if (confirmInput) confirmInput.addEventListener("input", evaluate);

    if (formEl) {
      formEl.addEventListener("submit", function (ev) {
        if (!evaluate()) {
          ev.preventDefault();
          if (alertBox) {
            alertBox.textContent =
              "Password must be 8-15 characters long and contain at least one uppercase letter, one number, and one special character (and match Confirm Password).";
            alertBox.style.display = "block";
          }
        }
      });
    }

    evaluate();
    return evaluate;
  };
})();
