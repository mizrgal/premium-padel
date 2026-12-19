// "הקלט תוצאה" / "הקלד תוצאה" - admin says or types the result, Claude finds the match, admin confirms.
(function () {
  const root = document.getElementById("voice-score");
  if (!root) return;
  const $ = (id) => document.getElementById(id);
  const startRow = $("vs-start"), recordBtn = $("vs-record"), typeBtn = $("vs-type"), inputBox = $("vs-input"), text = $("vs-text"), hint = $("vs-hint");
  const findBtn = $("vs-find"), errorBox = $("vs-error"), form = $("vs-confirm");

  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  let rec = null;

  function show(el, on) { el.hidden = !on; }
  function setError(msg) { errorBox.textContent = msg || ""; show(errorBox, !!msg); }

  function reset() {
    stopListening();
    show(inputBox, false); show(form, false); setError("");
    startRow.hidden = false;
  }

  function stopListening() {
    root.classList.remove("listening");
    if (rec) { rec.onend = null; try { rec.abort(); } catch (e) {} rec = null; }
  }

  function startTyping(keepText) {
    stopListening();
    setError(""); show(form, false); show(inputBox, true); startRow.hidden = true;
    if (!keepText) text.value = "";
    hint.textContent = "הקלידו את התוצאה, למשל: \"גל ורביב ניצחו 4:1 את אלי וצחי\", ואז \"חפש משחק\".";
    text.focus();
  }

  function start() {
    setError(""); show(form, false); show(inputBox, true); startRow.hidden = true;
    text.value = "";
    if (!SR) {
      hint.textContent = "ההקלטה לא נתמכת בדפדפן הזה - הקלידו או השתמשו במיקרופון של המקלדת, ואז \"חפש משחק\".";
      text.focus();
      return;
    }
    hint.textContent = "🎙️ מקשיב... למשל: \"גל ואלירן ניצחו 4:2 את רביב ויובל\"";
    rec = new SR();
    rec.lang = "he-IL";
    rec.interimResults = true;
    rec.continuous = false;
    rec.onresult = (e) => {
      text.value = Array.from(e.results).map((r) => r[0].transcript).join(" ");
    };
    rec.onerror = (e) => {
      if (e.error === "not-allowed" || e.error === "service-not-allowed") {
        hint.textContent = "אין הרשאה למיקרופון - אפשר להקליד את התוצאה.";
      } else if (e.error === "no-speech") {
        hint.textContent = "לא שמעתי כלום - נסו שוב או הקלידו.";
      }
    };
    rec.onend = () => {
      root.classList.remove("listening");
      rec = null;
      if (text.value.trim()) find();
      else if (hint.textContent.startsWith("🎙️")) hint.textContent = "לא שמעתי כלום - לחצו שוב על הקלט או הקלידו.";
    };
    root.classList.add("listening");
    try { rec.start(); } catch (e) { root.classList.remove("listening"); }
  }

  async function find() {
    stopListening();
    const said = text.value.trim();
    if (!said) { setError("אין טקסט לחיפוש"); return; }
    setError(""); show(form, false);
    findBtn.disabled = true; findBtn.textContent = "מחפש...";
    try {
      const resp = await fetch(root.dataset.parseUrl, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: said }),
        credentials: "same-origin",
      });
      const data = await resp.json();
      if (!data.ok) { setError(data.error); return; }
      form.action = data.action;
      $("vs-label").textContent = data.label;
      $("vs-pair-a").textContent = data.pair_a;
      $("vs-pair-b").textContent = data.pair_b;
      $("vs-score-a").value = data.score_a ?? "";
      $("vs-score-b").value = data.score_b ?? "";
      $("vs-note").textContent = data.note ? "💬 " + data.note : "שמעתי: \"" + said + "\"";
      const ex = $("vs-existing");
      ex.textContent = data.existing ? "⚠️ למשחק הזה כבר יש תוצאה (" + data.existing + ") - שמירה תעדכן אותה" : "";
      show(ex, !!data.existing);
      show(inputBox, false); show(form, true);
      startRow.hidden = true;
    } catch (e) {
      setError("משהו השתבש - נסו שוב");
    } finally {
      findBtn.disabled = false; findBtn.textContent = "חפש משחק";
    }
  }

  form.addEventListener("submit", (e) => {
    const a = $("vs-score-a").value, b = $("vs-score-b").value;
    if (a === b) { e.preventDefault(); setError("אין תיקו בפאדל - בדקו את התוצאה"); }
  });

  recordBtn.addEventListener("click", start);
  typeBtn.addEventListener("click", () => startTyping(false));
  findBtn.addEventListener("click", find);
  $("vs-cancel").addEventListener("click", reset);
  // back to the text box with the sentence kept, to fix it and search again (or press record)
  $("vs-retry").addEventListener("click", () => startTyping(true));
})();
