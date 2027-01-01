(function(){
  'use strict';
  var S = window.WaiterStore; // production API-backed store (waiter-store.js)
  if(/[?&]embed=1/.test(location.search)) document.body.classList.add('embed');

  // Sent lines live in the shared store (the kitchen sees them at once).
  // The cart (picked, not sent yet) stays on this device until Send.
  var state = S.read();
  var carts = {};            // tableKey -> [{d, q, notes}]
  var localParcels = [];     // parcel keys opened here but not sent yet
  var openKey = null, cat = 'top', query = '', openLine = -1, undo = null, sheet = false;
  var creatingParcel = false;
  var sectionOpen = {};
  var tableQuery = '';
  var roomChoice = {};
  var serveBusy = {};
  var billBusy = {};
  var cleanBusy = {};

  // Block accidental double activation of the same option. The key is based
  // on the action's data attributes, so it still works after a re-render.
  var lastAction = { key: '', at: 0 };
  function buttonKey(button) {
    var parts = [button.id || ''];
    if (button.dataset) {
      for (var key in button.dataset) parts.push(key + '=' + button.dataset[key]);
    }
    return parts.join('|') || (button.textContent || '').trim().slice(0, 30);
  }
  document.addEventListener('click', function (e) {
    var button = e.target.closest('button');
    if (!button || button.disabled) return;
    var key = buttonKey(button);
    var now = Date.now();
    if (key && lastAction.key === key && now - lastAction.at < 350) {
      e.preventDefault();
      e.stopImmediatePropagation();
      return;
    }
    lastAction = { key: key, at: now };
  }, true);
  var bill = null;           // open bill sheet: {k, mode, given}
  var qpad = null;           // open number pad: {d: dishId, line: index|-1, v: 'typed digits', fresh}
  var knownReady = null;

  function $(id){ return document.getElementById(id); }
  function esc(s){ return String(s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];}); }
  function rs(n){ return '₹' + n.toLocaleString('en-IN'); }
  function qty(lines){ return lines.reduce(function(s,l){return s+l.q;},0); }
  function amount(lines){ return lines.reduce(function(s,l){ var m=S.dish(l.d); var p=l.p!=null?Number(l.p):(m?m.p:0); return s+l.q*p; },0); }
  function cart(k){ return carts[k] || (carts[k] = []); }
  function isRoom(k){ return S.isRoomKey(k); }
  function sentOf(k){ return isRoom(k) ? S.roomLines(k) : state.lines.filter(function(l){ return l.t===k; }); }
  function isParcel(k){ return k.charAt(0)==='P'; }
  function num(k){ return k.slice(1); }
  function allLines(){ return (state.lines || []).concat(S.allRoomLines()); }
  function lineLabel(l){
    if(isRoom(l.t)) return '🛏 '+esc(l.booking_no || S.roomNo(l.t))+(l.room_number ? ' · Room '+esc(l.room_number) : '');
    return esc(S.tableLabel(l.t));
  }

  // Table life: free -> 🔥 in kitchen -> 🔔 take food -> 🍽 eating -> 🧾 bill -> 🧹 clean -> free
  function meta(k){ return (state.tables || {})[k] || {}; }
  function inKitchen(k){ return sentOf(k).some(function(l){ return l.st!=='served'; }); }
  function tState(k){
    var sent = sentOf(k), m = meta(k);
    if(m.clean) return 'clean';
    if(sent.some(function(l){return l.st==='ready';})) return 'ready';
    if(sent.some(function(l){return l.st==='new' || l.st==='cook';})) return 'cook';
    if(m.bill && sent.length) return 'bill';
    return sent.length ? 'eat' : 'free';
  }
  var ICON = {free:'', cook:'🔥', ready:'🔔', eat:'🍽', bill:'🧾', clean:'🧹'};
  var ST_ICON = {new:'⏳', cook:'🔥'};
  function beep(f){
    try{ var C=window.AudioContext||window.webkitAudioContext, c=new C(), o=c.createOscillator(), g=c.createGain();
      o.frequency.value=f; g.gain.value=.08; o.connect(g); g.connect(c.destination); o.start(); o.stop(c.currentTime+.15); setTimeout(function(){c.close();},400);}catch(e){}
  }

  /* ---------------- page 1: tables ---------------- */
  function tileHtml(k, assigned){
    if(assigned == null){ var info = S.tableInfo(k); assigned = info ? info.assigned !== false : true; }
    var st = tState(k), amt = st==='bill' ? S.billFor(k).total : amount(sentOf(k)) + amount(cart(k));
    // ✏ = dishes picked but not sent yet.
    var sub = assigned ? (ICON[st] + (cart(k).length ? ' ✏' : '')) : '🔒';
    if(st==='clean') amt = 0;
    return '<button class="tbl '+st+(isParcel(k)?' parcel':'')+'" data-t="'+k+'"'+(assigned?'':' disabled aria-disabled="true"')+' aria-label="'+(isParcel(k)?'Parcel ':'Table ')+num(k)+(assigned?'':' (view only)')+'">'+
      '<span class="n">'+(isParcel(k)?'🥡'+num(k):num(k))+'</span><span class="s">'+sub+'</span>'+
      '<span class="amt">'+(amt?rs(amt):'&nbsp;')+'</span></button>';
  }
  function roomTileState(b){
    if(!Number(b.food_total || 0)) return 'free';
    if(Number(b.amount_due || 0) > 0) return 'bill';
    return 'eat';
  }
  function roomTileHtml(b){
    var st = roomTileState(b), rooms = (b.rooms || []).join(', ');
    var due = Number(b.amount_due || 0);
    return '<button class="tbl room '+st+'" data-room="'+esc(S.roomKey(b.booking_no))+'" aria-label="Booking '+esc(b.booking_no)+'">'+
      '<span class="n">🛏</span><span class="s">'+esc(b.booking_no)+'</span>'+
      '<span class="amt">'+esc(rooms || 'No room')+(due?' · '+rs(due):'')+(b.checkout_overdue?' · ⚠ checkout passed':'')+'</span></button>';
  }
  function parcelKeys(){
    var keys = {};
    state.lines.forEach(function(l){ if(isParcel(l.t)) keys[l.t]=1; });
    (state.parcels || []).forEach(function(k){ keys[k]=1; });
    localParcels.forEach(function(k){ keys[k]=1; });
    return Object.keys(keys).sort(function(a,b){ return num(a)-num(b); });
  }
  function readyBar(){
    var ready = allLines().filter(function(l){return l.st==='ready';}).sort(function(a,b){return a.at-b.at;});
    if(!ready.length) return '';
    return '<div class="readybar"><h3>🔔 Take food <span style="font-size:18px;opacity:.85">('+ready.length+')</span></h3><div class="rb-items">'+
      ready.map(function(l){
        var m = S.dish(l.d);
        return '<span class="rb"><span class="tno">'+lineLabel(l)+'</span>'+l.q+'× <span class="e">'+m.e+'</span>'+
          '<button class="sv" data-serve="'+l.id+'" aria-label="Served '+esc(m.n)+' to '+lineLabel(l)+'">▶ 🍽</button></span>';
      }).join('')+'</div></div>';
  }
  function sectionIsOpen(name, assigned){
    return Object.prototype.hasOwnProperty.call(sectionOpen, name) ? sectionOpen[name] : assigned;
  }
  function tableMatches(k, q){
    q = (q || '').trim().toLowerCase();
    if(!q) return true;
    var info = S.tableInfo(k);
    var num = String(info ? info.number : k.slice(1)).toLowerCase();
    return num.indexOf(q)>-1 || ('t'+num).indexOf(q)>-1 || k.toLowerCase().indexOf(q)>-1;
  }
  function openTableByNumber(){
    var q = (tableQuery || '').trim().toLowerCase();
    if(!q){ toast('Enter a table number'); return; }
    var assignedKeys = S.tableKeys().filter(function(k){
      var info = S.tableInfo(k);
      return info && info.assigned !== false;
    });
    var match = assignedKeys.filter(function(k){
      var info = S.tableInfo(k);
      var num = String(info ? info.number : k.slice(1)).toLowerCase();
      return num === q || ('t'+num) === q || k.toLowerCase() === q;
    })[0];
    if(!match) match = assignedKeys.filter(function(k){ return tableMatches(k, q); })[0];
    if(!match){ toast('🔍 Table not found in your section'); return; }
    tableQuery = '';
    var input = $('tableFind');
    if(input) input.value = '';
    openTable(match);
  }
  function renderTables(){
    $('home').style.display='none'; $('legend').style.display='';
    var sectionNames = S.sectionGroups().filter(function(g){ return g.assigned; }).map(function(g){ return g.name; });
    $('title').innerHTML = '🧑‍🍳 <small>Tap a table'+(sectionNames.length ? ' · '+esc(sectionNames.join(', ')) : '')+'</small>';
    var groups = S.sectionGroups();
    var query = tableQuery.trim();
    if(query){
      groups = groups.map(function(g){
        return {name:g.name, assigned:g.assigned, tables:g.tables.filter(function(k){ return tableMatches(k, query); })};
      }).filter(function(g){ return g.tables.length; });
    }
    var body;
    if(!groups.length){
      body = query
        ? '<div class="empty"><span class="big">🔍</span>No table matches “'+esc(query)+'”</div>'
        : '<div class="empty"><span class="big">🪑</span>No tables configured</div>';
    } else {
      var hasAssigned = groups.some(function(g){ return g.assigned; });
      body = (hasAssigned ? '' : '<div class="empty"><span class="big">🔒</span>No section assigned. Ask your manager to assign one.</div>') +
        groups.map(function(g){
          return '<details class="section-acc" data-section="'+esc(g.name)+'"'+(sectionIsOpen(g.name, g.assigned)?' open':'')+'>'+
            '<summary><span>'+esc(g.name)+'</span><span class="sec-count">'+g.tables.length+' table'+(g.tables.length===1?'':'s')+(g.assigned?'':' · view only')+'</span></summary>'+
            '<div class="tables">'+g.tables.map(function(k){ return tileHtml(k, g.assigned); }).join('')+'</div></details>';
        }).join('');
    }
    var parcelKeysList = parcelKeys();
    var parcelOpen = sectionIsOpen('__parcel__', true);
    var roomList = S.roomBookings();
    var roomsOpen = sectionIsOpen('__rooms__', true);
    $('v1body').innerHTML = readyBar() +
      '<div class="sec first">🪑 Tables</div>'+body+
      '<details class="section-acc" data-section="__parcel__"'+(parcelOpen?' open':'')+'>'+
        '<summary><span>🥡 Parcel</span><span class="sec-count">'+parcelKeysList.length+' parcel'+(parcelKeysList.length===1?'':'s')+'</span></summary>'+
        '<div class="tables">'+parcelKeysList.map(function(k){ return tileHtml(k, true); }).join('')+
          '<button class="tbl newp" id="newParcel" aria-label="New parcel"><span class="n">➕</span><span class="s">🥡</span><span class="amt">&nbsp;</span></button></div>'+
      '</details>'+
      (S.roomsEnabled() ?
        '<details class="section-acc" data-section="__rooms__"'+(roomsOpen?' open':'')+'>'+
          '<summary><span>🛏 Rooms</span><span class="sec-count">'+roomList.length+' booking'+(roomList.length===1?'':'s')+'</span></summary>'+
          '<div class="tables">'+roomList.map(roomTileHtml).join('')+'</div>'+
        '</details>' : '');
  }

  /* ---------------- page 2: order ---------------- */
  function cartCount(id){ return cart(openKey).filter(function(l){return l.d===id;}).reduce(function(s,l){return s+l.q;},0); }

  function renderCats(){
    $('cats').innerHTML = S.CATS.map(function(c){
      return '<button class="cat'+(cat===c.id&&!query?' on':'')+'" data-cat="'+c.id+'"><span class="e">'+c.e+'</span>'+esc(c.n)+'</button>';
    }).join('');
  }
  function renderDishes(bumpId){
    var q = query.trim().toLowerCase();
    var list = S.MENU.filter(function(m){
      if(q) return m.n.toLowerCase().indexOf(q)>-1 || String(m.id)===q;
      return cat==='top' ? m.top : m.cat===cat;
    });
    $('dishes').innerHTML = list.length ? list.map(function(m){
      var c = cartCount(m.id);
      // Tap picture = +1. 🔢 = pick a number (10 rotis in two taps).
      return '<div class="dwrap"><button class="dish'+(c?' in':'')+(m.ok?'':' off')+(bumpId===m.id?' bump':'')+'" data-d="'+m.id+'"'+(m.ok?'':' disabled')+' aria-label="'+esc(m.n)+', '+rs(S.dish(m.id).p)+'">'+
        '<span class="veg'+(m.veg?'':' nv')+'"><i></i></span>'+
        (c?'<span class="cnt">'+c+'</span>':'')+
        '<span class="e">'+m.e+'</span><span class="nm">'+esc(m.n)+'</span><span class="pr">'+rs(S.dish(m.id).p)+'</span></button>'+
        (m.ok?'<button class="numbtn" data-qd="'+m.id+'" aria-label="How many '+esc(m.n)+'">🔢</button>':'')+'</div>';
    }).join('') : '<div class="empty" style="grid-column:1/-1"><span class="big">🤷</span>No dish found</div>';
  }
  function lineTags(notes){
    return notes.length ? '<div class="tags">'+notes.map(function(n){
      return '<span class="tag'+(S.isAllergy(n)?' danger':'')+'">'+S.noteIcon(n)+' '+esc(n)+'</span>';
    }).join('')+'</div>' : '';
  }
  function renderTicket(){
    var c = cart(openKey), sent = sentOf(openKey);
    var newQ = qty(c), html = '';
    if(c.length){
      html += '<div class="grp-t">✏ NEW <span style="color:var(--blue)">('+newQ+')</span></div>';
      html += c.map(function(l,i){
        var m = S.dish(l.d);
        return '<div class="ln'+(openLine===i?' open':'')+'">'+
          '<div class="r"><span class="e">'+m.e+'</span><span class="nm">'+esc(m.n)+'<small>'+rs(m.p*l.q)+'</small></span>'+
            '<button class="notebtn" data-note="'+i+'" aria-label="Special request">📝</button>'+
            '<span class="qb"><button data-minus="'+i+'" aria-label="One less">'+(l.q===1?'🗑':'−')+'</button><button class="qn" data-qline="'+i+'" aria-label="Type quantity">'+l.q+'</button><button class="plus" data-plus="'+i+'" aria-label="One more">+</button></span></div>'+
          lineTags(l.notes)+
          '<div class="notes">'+S.NOTES.map(function(n){
            var on = l.notes.indexOf(n[0])>-1;
            return '<button class="nt'+(n[2]?' danger':'')+(on?' on':'')+'" data-ln="'+i+'" data-nt="'+esc(n[0])+'"><span class="ic">'+n[1]+'</span>'+esc(n[0])+'</button>';
          }).join('')+'</div></div>';
      }).join('');
    }
    if(sent.length){
      html += '<div class="grp-t">👨‍🍳 SENT TO KITCHEN</div>';
      // Ready first: that is what the waiter must act on.
      var order = {ready:0, cook:1, new:2, served:3};
      var roomOrder = isRoom(openKey);
      html += sent.slice().sort(function(a,b){ return order[a.st]-order[b.st] || a.at-b.at; }).map(function(l){
        var m = S.dish(l.d);
        var st = l.st==='ready' ? (roomOrder ? '<span class="st ready">🔔</span>' : '<button class="st ready" data-serve="'+l.id+'" aria-label="Mark served">🔔 ▶ 🍽</button>')
               : l.st==='served' ? '<span class="st served">🍽 ✓</span>'
               : '<span class="st '+l.st+'">'+ST_ICON[l.st]+'</span>';
        return '<div class="ln sent'+(l.st==='served'?' done':'')+'"><div class="r"><span class="q">'+l.q+'×</span><span class="e">'+m.e+'</span>'+
          '<span class="nm">'+esc(m.n)+'</span>'+st+
          (roomOrder ? '' : '<button class="again" data-again="'+l.id+'" aria-label="One more '+esc(m.n)+'">+1</button>')+'</div>'+lineTags(l.notes)+'</div>';
      }).join('');
    }
    if(!html) html = '<div class="empty"><span class="big">👈</span>Tap pictures to add dishes</div>';
    var roomPicker = '';
    if(isRoom(openKey)){
      var rb = S.roomBookingFor(openKey);
      if(rb && rb.rooms && rb.rooms.length > 1){
        var picked = roomChoice[rb.booking_no] || rb.rooms[0];
        roomPicker = '<div class="room-pick">Deliver to <select id="roomPick">'+
          rb.rooms.map(function(r){ return '<option value="'+esc(r)+'"'+(r===picked?' selected':'')+'>Room '+esc(r)+'</option>'; }).join('')+
          '</select></div>';
      }
    }
    $('tkBody').innerHTML = roomPicker + html;
    $('tkTitle').textContent = '🧾 ' + (isRoom(openKey) ? '🛏 '+S.roomNo(openKey) : (isParcel(openKey) ? '🥡' : 'Table ') + num(openKey));

    var total = amount(sent) + amount(c);
    var send = '<button class="send" data-send="1"'+(newQ?'':' disabled')+'>'+(newQ?'<span class="badge">'+newQ+'</span>':'')+'▶ 👨‍🍳 Send</button>';
    var canBill = sent.length && !c.length && !inKitchen(openKey);
    var main;
    if(isRoom(openKey)){
      main = canBill
        ? '<button class="billbtn" data-room-bill="1">🧾 Food bill ▶</button>'
        : send;
    } else {
      var billBtn = '<button class="billbtn" data-bill="1">🧾 Bill ▶ 💰</button>';
      main = canBill ? billBtn : send;
    }
    var hint = (sent.length && !c.length && inKitchen(openKey)) ? '<div class="hint">🧾 Bill after all food is 🍽 served</div>' : '';
    $('tkFoot').innerHTML = '<div class="sum"><span>Total</span><b>'+rs(total)+'</b></div>' + hint + main;

    var ready = sent.filter(function(l){return l.st==='ready';}).length;
    $('bar').innerHTML = '<button class="see" id="seeTicket">🧾 '+rs(total)+(ready?' <span class="bell">🔔 '+ready+'</span>':'')+'</button>' + main;
    $('ticket').classList.toggle('open', sheet);
  }
  function renderOrder(bumpId){
    $('home').style.display=''; $('legend').style.display='none';
    if(isRoom(openKey)){
      var rb = S.roomBookingFor(openKey);
      $('title').innerHTML = '<span class="tno">🛏 '+esc(S.roomNo(openKey))+'</span><small>'+esc(rb ? rb.guest_name : 'Room service')+'</small>';
    } else {
      $('title').innerHTML = '<span class="tno">'+(isParcel(openKey)?'🥡 '+num(openKey):num(openKey))+'</span><small>'+(isParcel(openKey)?'Parcel':'Table')+'</small>';
    }
    renderCats(); renderDishes(bumpId); renderTicket();
  }

  /* ---------------- bill sheet ---------------- */
  function drawUpiQr(uri, total){
    var el = document.getElementById('waiterQr');
    if(!el || !window.QRCode) return;
    var level = window.QRCode.CorrectLevel.M;
    var modules = 41;
    try {
      var probe = new window.QRCode(document.createElement('div'), {
        text: uri,
        width: 64,
        height: 64,
        correctLevel: level,
      });
      modules = probe._oQRCode.getModuleCount();
    } catch (e) {}
    var scale = Math.max(3, Math.floor(220 / modules));
    var size = modules * scale;
    var margin = scale * 4;
    var holder = document.createElement('div');
    new window.QRCode(holder, {
      text: uri,
      width: size,
      height: size,
      correctLevel: level,
    });
    var source = holder.querySelector('canvas');
    if(!source) return;
    var canvas = document.createElement('canvas');
    canvas.width = size + margin * 2;
    canvas.height = size + margin * 2;
    var ctx = canvas.getContext('2d');
    ctx.fillStyle = '#fff';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(source, margin, margin);
    el.innerHTML = '';
    el.setAttribute('aria-label', 'UPI QR for ' + rs(total));
    el.appendChild(canvas);
  }
  function cashChoices(total){
    var out = [total], up100 = Math.ceil(total/100)*100;
    [up100, 500, 1000, 2000].forEach(function(v){ if(v>total && out.indexOf(v)<0) out.push(v); });
    return out.sort(function(a,b){return a-b;}).slice(0,5);
  }
  function renderBill(){
    var on = !!bill && sentOf(bill.k).length > 0;
    $('billModal').classList.toggle('on', on);
    if(!on) return;
    var k = bill.k, lines = sentOf(k), b = S.billFor(k);
    // Same dish ordered in two rounds = one bill line.
    var merged = {}, prices = {}, order = [];
    lines.forEach(function(l){
      if(!merged[l.d]){ merged[l.d] = 0; order.push(l.d); prices[l.d] = l.p!=null?Number(l.p):S.dish(l.d).p; }
      merged[l.d] += l.q;
    });
    var pay = '';
    if(bill.mode==='upi'){
      pay = b.upi_configured
        ? '<div id="waiterQr" class="qr"></div><div style="font-weight:900;font-size:22px">📱 Scan ▶ '+rs(b.total)+'</div><div class="hint">UPI QR · amount included</div>'
        : '<div class="hint">UPI is not configured for this restaurant.</div>';
    }
    if(bill.mode==='cash'){
      pay = '<div class="cash">'+cashChoices(b.total).map(function(v){
        return '<button class="'+(bill.given===v?'on':'')+'" data-given="'+v+'">💵 '+(v===b.total?'Exact':rs(v))+'</button>';
      }).join('')+'</div>'+
      (bill.given ? '<div class="change">'+(bill.given>b.total ? '↩ Give back '+rs(bill.given-b.total) : '✓ No change')+'</div>' : '');
    }
    if(bill.mode==='card') pay = '<div style="font-size:60px">💳</div><div style="font-weight:900;font-size:22px">Swipe / tap card ▶ '+rs(b.total)+'</div>';
    var ready = bill.mode && (bill.mode!=='cash' || bill.given || !b.total) && (bill.mode!=='upi' || b.upi_configured);
    $('bsheet').innerHTML =
      '<div class="bs-head"><span>🧾 '+(isParcel(k)?'🥡 Parcel ':'Table ')+num(k)+'</span><button data-billclose="1" aria-label="Close">✕</button></div>'+
      '<div class="bs-body">'+
        order.map(function(id){ var m = S.dish(id);
          return '<div class="bl"><span class="q">'+merged[id]+'×</span><span class="e">'+m.e+'</span><span class="nm">'+esc(m.n)+'</span><span class="p">'+rs(merged[id]*prices[id])+'</span></div>';
        }).join('')+
        '<div class="tot"><div><span>Subtotal</span><b>'+rs(b.sub)+'</b></div><div><span>CGST</span><span>'+rs(b.cgst)+'</span></div>'+
          '<div><span>SGST</span><span>'+rs(b.sgst)+'</span></div>'+(b.paid ? '<div><span>Already paid</span><span>- '+rs(b.paid)+'</span></div>' : '')+'<div class="big"><span>'+(b.paid ? 'Due' : 'Total')+'</span><span>'+rs(b.total)+'</span></div></div>'+
        '<div class="modes">'+[['cash','💵','Cash'],['upi','📱','UPI'],['card','💳','Card']].map(function(m){
          return '<button class="mode'+(bill.mode===m[0]?' on':'')+'" data-mode="'+m[0]+'"><span class="ic">'+m[1]+'</span>'+m[2]+'</button>';
        }).join('')+'</div>'+
        '<div class="pay">'+pay+'</div>'+
      '</div>'+
      '<div class="bs-foot"><button class="print" data-print="1">🖨 Print</button>'+
        '<button class="paid" data-paid="1"'+(ready?'':' disabled')+'>✅ Paid '+rs(b.total)+'</button></div>';
    if(bill.mode==='upi' && b.upi_configured && b.upi_uri) drawUpiQr(b.upi_uri, b.total);
  }
  function openBill(k){
    if(billBusy[k]) return;
    billBusy[k] = true;
    bill = {k:k, mode:null, given:0};
    renderBill();
    S.requestBill(k).then(function(){ return S.refresh(); }).then(function(){ renderBill(); }).catch(function(e){
      toast('Could not request bill: '+e.message);
    }).finally(function(){ delete billBusy[k]; });
  }
  function markPaid(){
    if(!bill || markPaid.busy) return;
    markPaid.busy = true;
    var k = bill.k, mode = bill.mode, b = S.billFor(k);
    var btn = document.querySelector('[data-paid]');
    if(btn) btn.disabled = true;
    S.markPaid(k, mode).then(function(res){
      bill = null; renderBill();
      // The official invoice exists only once payment is recorded.
      if(res.invoices && res.invoices.length){
        var ids = res.order_ids;
        thermalPrint('/waiter/print', {order_ids:ids}, function(){ window.open('/waiter/receipt?order_ids='+ids.join(','),'_blank'); });
      }
      carts[k] = [];
      localParcels = localParcels.filter(function(x){ return x!==k; });
      beep(1320); setTimeout(function(){beep(1568);},150);
      toast('✅ '+rs(b.total)+' '+({cash:'💵',upi:'📱',card:'💳'})[mode]+' · #'+(res.order_no || res.bill_no || ''));
      show(1);
      S.refresh().catch(function(){});
    }).catch(function(e){
      toast('Payment failed: '+e.message);
      if(btn) btn.disabled = false;
    }).finally(function(){ markPaid.busy = false; });
  }
  // Tap a 🧹 table after cleaning: it becomes free for the next guests.
  function markClean(k){
    if(cleanBusy[k]) return;
    cleanBusy[k] = true;
    S.markClean(k).then(function(){
      toast('✅ '+(isParcel(k)?'🥡':'Table ')+num(k)+' free');
      return S.refresh();
    }).catch(function(e){ toast('Could not clear table: '+e.message); })
      .finally(function(){ delete cleanBusy[k]; });
  }

  /* ---------------- number pad ---------------- */
  var QUICK = [2,3,4,5,6,8,10,12,15,20];
  // From a dish picture: edits its plain line. From the ticket: edits that line.
  function openQty(dishId, lineIdx){
    var c = cart(openKey), cur = 0;
    if(lineIdx>-1) cur = c[lineIdx].q;
    else { var pl = c.filter(function(l){ return l.d===dishId && !l.notes.length; })[0]; cur = pl ? pl.q : 0; }
    qpad = {d:dishId, line:lineIdx, v:String(cur||''), fresh:true};
    renderQty();
  }
  function renderQty(){
    $('qtyModal').classList.toggle('on', !!qpad);
    if(!qpad) return;
    var m = S.dish(qpad.d), n = +qpad.v || 0;
    var line = qpad.line>-1 ? cart(openKey)[qpad.line] : null;
    var keys = [1,2,3,4,5,6,7,8,9,'⌫',0,'C'];
    $('qsheet').innerHTML =
      '<div class="qs-head"><span class="e">'+m.e+'</span><span class="nm">'+esc(m.n)+
        (line && line.notes.length ? '<br><small style="font-size:15px;color:var(--grey)">'+line.notes.map(S.noteIcon).join(' ')+'</small>' : '')+
        '</span><button data-qclose="1" aria-label="Close">✕</button></div>'+
      '<div class="qshow" aria-live="polite">'+n+'<span style="font-size:36px">×</span></div>'+
      '<div class="qquick">'+QUICK.map(function(v){ return '<button class="'+(n===v?'on':'')+'" data-qset="'+v+'">'+v+'</button>'; }).join('')+'</div>'+
      '<div class="qkeys">'+keys.map(function(k){ return '<button data-qkey="'+k+'">'+k+'</button>'; }).join('')+'</div>'+
      '<button class="qok'+(n?'':' del')+'" data-qok="1">'+(n ? '✓ '+n+'× '+m.e+'  '+rs(n*m.p) : '🗑 Remove')+'</button>';
  }
  function applyQty(){
    var n = Math.min(99, +qpad.v || 0), c = cart(openKey), d = qpad.d;
    var idx = qpad.line;
    if(idx<0) idx = c.findIndex ? c.findIndex(function(l){ return l.d===d && !l.notes.length; }) : -1;
    if(idx>-1){ if(n) c[idx].q = n; else { c.splice(idx,1); openLine=-1; } }
    else if(n) c.push({d:d, q:n, notes:[]});
    qpad = null; renderQty();
    beep(740); renderOrder(d);
  }

  function render(){ if(openKey) renderOrder(); else renderTables(); renderBill(); renderQty(); }
  function show(v){
    $('v1').classList.toggle('on',v===1); $('v2').classList.toggle('on',v===2);
    if(v===1){ openKey=null; sheet=false; qpad=null; S.setActiveTable(null); }
    render();
  }
  function openTable(k){ S.setActiveTable(k); openKey=k; cat='top'; query=''; $('find').value=''; openLine=-1; sheet=false; show(2); $('menu').scrollTop=0; }
  function openRoom(k){
    var b = S.roomBookingFor(k);
    if(!b){ toast('Booking not found'); return; }
    if(b.checkout_overdue) toast('⚠ Checkout time has passed for this booking');
    if(!roomChoice[b.booking_no]) roomChoice[b.booking_no] = (b.rooms && b.rooms[0]) || '';
    openTable(k);
    S.loadRoom(k).then(function(){ render(); }).catch(function(e){ toast('Could not load booking: '+e.message); });
  }

  /* ---------------- actions ---------------- */
  var toastT;
  function toast(msg, undoFn){
    undo = undoFn || null;
    $('toastMsg').textContent = msg; $('undo').style.display = undo ? '' : 'none';
    $('toast').classList.add('show'); clearTimeout(toastT);
    toastT = setTimeout(function(){ $('toast').classList.remove('show'); undo=null; }, 5000);
  }

  // Tap a picture = +1. It joins the plain (no request) line of that dish.
  function addDish(id, notes){
    notes = notes || [];
    var key = notes.slice().sort().join(',');
    var c = cart(openKey), line = c.filter(function(l){return l.d===id && l.notes.slice().sort().join(',')===key;})[0];
    if(line) line.q++; else c.push({d:id, q:1, notes:notes.slice()});
    beep(740);
  }
  function sendOrder(){
    var k = openKey, c = cart(k); if(!c.length || sendOrder.busy) return;
    var n = qty(c), sentCart = c.slice();
    var roomOrder = isRoom(k), booking = roomOrder ? S.roomBookingFor(k) : null;
    if(roomOrder && !booking){ toast('This booking is no longer open'); return; }
    var room = roomOrder ? (roomChoice[booking.booking_no] || (booking.rooms && booking.rooms[0]) || '') : '';
    if(roomOrder && !room){ toast('Add a room to this booking first'); return; }
    sendOrder.busy = true;
    var request = roomOrder ? S.sendRoomOrder(k, room, c) : S.sendOrder(k, c);
    request.then(function(res){
      carts[k] = []; openLine = -1; sheet = false;
      localParcels = localParcels.filter(function(x){ return x!==k; });
      beep(660); setTimeout(function(){beep(990);},150);
      if(roomOrder){
        toast('▶ 🛏 '+n+' sent to room '+room);
        return S.loadRoom(k).then(function(){ return S.refreshRooms(); }).then(function(){ render(); });
      }
      // Undo only takes back dishes the kitchen has not started yet.
      toast('▶ 👨‍🍳 '+n+' sent', function(){
        S.undoOrder(res.order_id).then(function(){
          if(!cart(k).length) carts[k] = sentCart;
          return S.refresh();
        }).then(function(){ render(); }).catch(function(e){ toast('Undo failed: '+e.message); });
      });
      // Back to the tables so the waiter can go to the next table.
      show(1);
      return S.refresh();
    }).catch(function(e){
      toast('Could not send order: '+e.message);
    }).finally(function(){ sendOrder.busy = false; });
  }
  function serve(id){
    if(serveBusy[id]) return;
    serveBusy[id] = true;
    var line = allLines().filter(function(l){return l.id===id;})[0]; if(!line) { delete serveBusy[id]; return; }
    S.serve(id).then(function(){
      beep(1320);
      toast('🍽 ✓ '+lineLabel(line)+' · '+line.q+'× '+S.dish(line.d).e, function(){
        S.unserve(id).then(function(){ return S.refresh(); }).catch(function(e){
          toast('Undo failed: '+e.message);
        });
      });
      return S.refresh();
    }).catch(function(e){ toast('Could not mark served: '+e.message); })
      .finally(function(){ delete serveBusy[id]; });
  }

  document.addEventListener('click', function(e){
    var b = e.target.closest('button'); if(!b || b.disabled) return;
    var d = b.dataset;
    if(b.id==='newParcel'){
      if(creatingParcel) return;
      creatingParcel = true;
      S.newParcel().then(function(res){
        localParcels.push(res.key); openTable(res.key); return S.refresh();
      }).catch(function(e){ toast('Could not create parcel: '+e.message); })
        .finally(function(){ creatingParcel = false; });
      return;
    }
    if(b.id==='newRoomBooking'){
      window.open('/rooms.html', '_blank');
      return;
    }
    if(b.id==='newRoomBooking'){
      window.open('/rooms.html', '_blank');
      return;
    }
    if(d.room){ openRoom(d.room); return; }
    if(d.t){
      var ts = tState(d.t);
      if(ts==='clean'){ markClean(d.t); return; }
      openTable(d.t);
      if(ts==='bill') openBill(d.t);   // 🧾 table: go straight to payment
      return;
    }
    if(b.id==='home'){ show(1); return; }
    // number pad
    if(d.qd){ openQty(+d.qd, -1); return; }
    if(d.qline!=null && openKey){ var ql = cart(openKey)[+d.qline]; if(ql) openQty(ql.d, +d.qline); return; }
    if(qpad){
      if(d.qclose){ qpad = null; renderQty(); return; }
      if(d.qset){ qpad.v = d.qset; qpad.fresh = false; renderQty(); return; }
      if(d.qkey!=null){
        var k = d.qkey;
        if(k==='C') qpad.v = '';
        else if(k==='⌫') qpad.v = qpad.v.slice(0,-1);
        else { if(qpad.fresh) qpad.v = ''; if(qpad.v.length<2) qpad.v = (qpad.v + k).replace(/^0+/,''); }
        qpad.fresh = false; renderQty(); return;
      }
      if(d.qok){ applyQty(); return; }
    }
    // bill sheet
    if(d.roomBill && openKey){
      var room = '/rooms/bookings/'+encodeURIComponent(S.roomNo(openKey));
      thermalPrint(room+'/print', null, function(){ window.open(room+'/receipt','_blank'); });
      return;
    }
    if(d.bill){ sheet=false; renderTicket(); openBill(openKey); return; }
    if(d.billclose){ bill=null; renderBill(); return; }
    if(d.mode && bill){ bill.mode=d.mode; bill.given=0; renderBill(); return; }
    if(d.given && bill){ bill.given=+d.given; renderBill(); return; }
    if(d.print && bill){
      var table = '/waiter/tables/'+encodeURIComponent(bill.k);
      thermalPrint(table+'/print', null, function(){ window.open(table+'/receipt','_blank'); });
      return;
    }
    if(d.paid && bill){ markPaid(); return; }
    if(d.serve){ serve(+d.serve); return; }
    if(d.cat){ cat=d.cat; query=''; $('find').value=''; renderCats(); renderDishes(); $('menu').scrollTop=0; return; }
    if(d.d){ addDish(+d.d); renderOrder(+d.d); return; }
    if(!openKey) return;
    var c = cart(openKey);
    if(d.again){
      var src = state.lines.filter(function(l){return l.id===+d.again;})[0];
      if(src){ addDish(src.d, src.notes); renderOrder(src.d); toast('+1 '+S.dish(src.d).e+' ✏'); }
      return;
    }
    if(d.plus!=null){ c[+d.plus].q++; renderOrder(); return; }
    if(d.minus!=null){
      var i=+d.minus, l=c[i];
      if(l.q>1){ l.q--; renderOrder(); return; }
      var removed = c.splice(i,1)[0]; openLine=-1; renderOrder();
      toast('🗑 '+S.dish(removed.d).e, function(){ c.splice(i,0,removed); render(); }); return;
    }
    if(d.note!=null){ openLine = openLine===+d.note ? -1 : +d.note; renderTicket(); return; }
    if(d.nt){
      var ln = c[+d.ln], at = ln.notes.indexOf(d.nt);
      if(at>-1) ln.notes.splice(at,1);
      else {
        // Spicy / Extra spicy / Mild are one choice.
        var heat = ['Spicy','Extra spicy','Mild'];
        if(heat.indexOf(d.nt)>-1) ln.notes = ln.notes.filter(function(n){return heat.indexOf(n)<0;});
        ln.notes.push(d.nt);
      }
      // Merge with an identical line so the kitchen gets one line per dish + request.
      var key = function(x){ return x.d+'|'+x.notes.slice().sort().join(','); };
      for(var j=0;j<c.length;j++){
        if(j!==+d.ln && key(c[j])===key(ln)){ c[j].q += ln.q; c.splice(+d.ln,1); openLine = j>+d.ln ? j-1 : j; break; }
      }
      renderOrder(); return;
    }
    if(d.send){ sendOrder(); return; }
    if(b.id==='seeTicket'){ sheet=true; renderTicket(); return; }
    if(b.id==='tkClose'){ sheet=false; renderTicket(); return; }
  });
  var tableFind = $('tableFind');
  if(tableFind){
    tableFind.addEventListener('input', function(){ tableQuery = this.value; renderTables(); });
    tableFind.addEventListener('keydown', function(e){ if(e.key==='Enter'){ e.preventDefault(); openTableByNumber(); } });
  }
  var tableGo = $('tableGo');
  if(tableGo) tableGo.addEventListener('click', openTableByNumber);
  $('find').addEventListener('input', function(){ query=this.value; renderCats(); renderDishes(); });
  $('undo').addEventListener('click', function(){ if(undo){ undo(); undo=null; } $('toast').classList.remove('show'); });
  var resetBtn = $('reset');
  if(resetBtn) resetBtn.addEventListener('click', function(){ carts = {}; localParcels = []; bill = null; S.refresh().then(function(){ show(1); }); });
  var devices = $('devices');
  if(devices) devices.addEventListener('click', function(e){
    var b=e.target.closest('[data-dev]'); if(!b) return;
    [].forEach.call(this.children,function(x){x.classList.toggle('on',x===b);});
    $('stage').className='stage '+(b.dataset.dev==='auto'?'':b.dataset.dev);
  });

  // Preserve accordion open/closed state across realtime/poll re-renders.
  document.addEventListener('change', function(e){
    if(e.target && e.target.id === 'roomPick' && openKey && isRoom(openKey)){
      roomChoice[S.roomNo(openKey)] = e.target.value;
    }
  });
  document.addEventListener('toggle', function(e){
    var el = e.target;
    if(el && el.classList && el.classList.contains('section-acc')){
      var key = el.getAttribute('data-section');
      if(key) sectionOpen[key] = el.open;
    }
  }, true);

  // Live updates from the kitchen: ring when something becomes ready.
  function readyIds(s){ var o={}; allLines().forEach(function(l){ if(l.st==='ready') o[l.id]=1; }); return o; }
  knownReady = null;
  S.subscribe(function(s){
    state = s;
    var first = knownReady === null;
    var now = readyIds(s);
    var fresh = first ? [] : Object.keys(now).filter(function(id){ return !knownReady[id]; });
    knownReady = now;
    if(!first && fresh.length){
      beep(1040); setTimeout(function(){beep(1320);},180);
      var l = allLines().filter(function(x){ return x.id===+fresh[0]; })[0];
      toast('🔔 '+lineLabel(l)+': '+l.q+'× '+S.dish(l.d).e+(fresh.length>1?'  +'+(fresh.length-1):''));
    }
    // Don't re-render the order screen under the waiter's finger for kitchen-only
    // changes; the ticket part is cheap and safe to refresh.
    if(openKey) renderTicket(); else renderTables();
    renderBill();
  });

  S.refresh().then(function(){
    render();
    S.startRealtime();
  }).catch(function(e){
    $('v1body').innerHTML = '<div class="empty"><span class="big">⚠️</span>'+esc(e.message)+'</div>';
  });
})();