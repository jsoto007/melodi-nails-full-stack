// Stands in for https://js.stripe.com in the browser tests: one "Pay now" button.
window.Stripe = Object.assign(
  () => ({
    elements() {},
    createToken() {},
    createPaymentMethod() {},
    confirmCardPayment() {},
    registerAppInfo() {},
    _registerWrapper() {},
    async createEmbeddedCheckoutPage({ clientSecret, fetchClientSecret }) {
      const secret = clientSecret || (await fetchClientSecret());
      const id = secret.replace(/_secret$/, '');
      let button;
      return {
        mount(target) {
          button = document.createElement('button');
          button.textContent = 'Pay now (test)';
          button.onclick = async () => {
            await fetch(`/api/_e2e/pay/${id}`, { method: 'POST' });
            window.location.href = `/booking/confirmation?session_id=${id}`;
          };
          (typeof target === 'string' ? document.querySelector(target) : target).append(
            button
          );
        },
        unmount() {
          button?.remove();
        },
        destroy() {
          button?.remove();
        },
      };
    },
  }),
  { version: 'test' }
);
