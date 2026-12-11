
"""Talk to the bot in your terminal -- no WhatsApp needed.
Run:  python chat_test.py
Type 'quit' to stop, 'reset' to start a fresh customer."""
from dotenv import load_dotenv

load_dotenv()
from brain import get_reply  # noqa: E402

history = []
print("NEXORA bot tester. You are the customer. Type 'quit' to exit.\n")
while True:
    try:
        user = input("Customer: ").strip()
    except (EOFError, KeyboardInterrupt):
        break
    if not user:
        continue
    if user.lower() == "quit":
        break
    if user.lower() == "reset":
        history = []
        print("-- new customer --\n")
        continue
    reply, handoff = get_reply(history, user)
    history += [{"role": "user", "content": user}, {"role": "assistant", "content": reply}]
    print(f"\nBot: {reply}")
    if handoff:
        print("     >>> [HANDOFF] the team would be alerted here <<<")
    print()
