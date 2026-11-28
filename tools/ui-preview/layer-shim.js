// Minimal stand-in for aaPanel's `layer` dialog library (preview only).
window.layer = (function () {
  var seq = 0;
  function close(idx) { $('[data-shim="' + idx + '"]').remove(); }
  function open(o) {
    var idx = ++seq;
    var width = Array.isArray(o.area) ? o.area[0] : (o.area || '500px');
    var height = Array.isArray(o.area) ? o.area[1] : null;
    var shade = $('<div class="shim-shade">').attr('data-shim', idx);
    var box = $('<div class="shim-box">').attr('data-shim', idx).css({ width: width });
    if (height) box.css({ height: height });
    box.append($('<div class="shim-title">').html(o.title || ''));
    box.append($('<div class="shim-content">').html(o.content || ''));
    if (o.btn) {
      var btns = $('<div class="shim-btns">');
      o.btn.forEach(function (label, i) {
        $('<a>').text(label).appendTo(btns).click(function () {
          if (i === 0 && o.yes) o.yes(idx); else close(idx);
        });
      });
      box.append(btns);
    }
    $('body').append(shade, box);
    if (o.success) o.success(box, idx);
    return idx;
  }
  return {
    open: open,
    close: close,
    msg: function (text, opts) {
      var el = $('<div class="shim-msg">').html(text).appendTo('body');
      setTimeout(function () { el.remove(); }, (opts && opts.time) || 2000);
      return ++seq;
    },
    confirm: function (text, opts, yes) {
      return open({ title: (opts && opts.title) || 'Confirm', content: '<div style="padding:20px">' + text + '</div>',
        area: '420px', btn: ['OK', 'Cancel'], yes: yes });
    }
  };
})();
