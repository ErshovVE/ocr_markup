# JS matches nav buttons by literal '←'/'→' text in editor_view.py —
# keep button labels unchanged or hotkeys silently break.
from streamlit.components.v1 import html


def register_hotkeys() -> None:
    """Регистрирует горячие клавиши через HTML/JS компонент.

    Ссылка на обработчик хранится на window.parent, а не на window iframe'а:
    Streamlit пересоздаёт iframe на реранах, и хранение внутри iframe приводило
    к накоплению старых слушателей на parent.document.
    """
    hotkeys_html = """
    <script>
    try {
        const parentWin = window.parent;
        const parentDoc = parentWin.document;

        if (parentWin.__ocrMarkupHotkeyHandler) {
            parentDoc.removeEventListener('keydown', parentWin.__ocrMarkupHotkeyHandler);
        }

        parentWin.__ocrMarkupHotkeyHandler = function(e) {
            if (e.target && (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA')) {
                return;
            }
            if (e.key === 'ArrowLeft') {
                e.preventDefault();
                const buttons = parentDoc.querySelectorAll('button');
                buttons.forEach(btn => {
                    if (btn.textContent.includes('←') && !btn.disabled) {
                        btn.click();
                    }
                });
            } else if (e.key === 'ArrowRight') {
                e.preventDefault();
                const buttons = parentDoc.querySelectorAll('button');
                buttons.forEach(btn => {
                    if (btn.textContent.includes('→') && !btn.disabled) {
                        btn.click();
                    }
                });
            }
        };

        parentDoc.addEventListener('keydown', parentWin.__ocrMarkupHotkeyHandler);
    } catch (err) {
        // Игнорируем ограничения доступа к parent.document в sandbox-окружении
    }
    </script>
    """
    html(hotkeys_html, height=0)
