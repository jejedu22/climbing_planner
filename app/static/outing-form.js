(function () {
  var form = document.getElementById('outing-form');
  if (!form) return;
  function sync() {
    var checked = form.querySelector('input[name=kind]:checked');
    var isEvent = checked && checked.value === 'event';
    form.querySelectorAll('.only-event').forEach(function (el) { el.hidden = !isEvent; });
  }
  form.querySelectorAll('input[name=kind]').forEach(function (r) { r.addEventListener('change', sync); });
  sync();
})();
