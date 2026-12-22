// Gates: transcript click-to-fill + dynamic moment pick rows.
  function fillFromSeg(seg) {
    if (!seg || seg.classList.contains('seg-trust-degraded') || seg.classList.contains('seg-trust-rejected')) return;
    var card = seg.closest('.card'); if (!card) return;
    var rows = card.querySelectorAll('.pick-row');
    for (let i = 0; i < rows.length; i++) {
      const s = rows[i].querySelector('[name=pick_start]');
      if (s && !s.value) {
        s.value = seg.dataset.start;
        const en = rows[i].querySelector('[name=pick_end]'); if (en) en.value = seg.dataset.end;
        const rsn = rows[i].querySelector('[name=pick_reason]'); if (rsn) rsn.focus();
        break;
      }
    }
  }
  document.addEventListener('click', (e) => {
    var seg = e.target.closest('.seg'); if (seg) fillFromSeg(seg);
    var add = e.target.closest('[data-add-pick]');
    if (add) {
      const box = add.closest('form').querySelector('.pick-rows');
      if (!box) return;
      const row = box.querySelector('.pick-row');
      if (row) box.appendChild(row.cloneNode(true));
    }
  });
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    var seg = e.target.closest('.seg'); if (!seg) return;
    e.preventDefault();
    fillFromSeg(seg);
  });
