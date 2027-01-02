// jsdom does not implement the native dialog lifecycle. Only emulate the
// open attribute here. Browser tests must exercise native inertness and Tab.
if (!HTMLDialogElement.prototype.showModal) {
  HTMLDialogElement.prototype.showModal = function () {
    this.open = true;
  };
  HTMLDialogElement.prototype.close = function () {
    this.open = false;
  };
}
