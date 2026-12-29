"""Safe fallback. No binding operation without the approval controller."""
def decide(m):
    import brain
    return brain.fallback(m,{})
def answer(m,buyer,price):
    return False,"ההצעה נרשמה; נדרש אישור הבעלים."
