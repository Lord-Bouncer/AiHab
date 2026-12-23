import unittest
from unittest.mock import patch
import bot
import providers as api


class Test(unittest.TestCase):
    def setUp(self):
        bot.db = dict(chat="1", chats={"1":[]}, accounts={
            "one":dict(kind="gpt"), "two":dict(kind="gem")})
        for name in ("save", "send"):
            p = patch.object(bot, name)
            p.start()
            self.addCleanup(p.stop)

    @patch("providers.models", return_value=["a","b"])
    @patch("providers.ask", side_effect=["answer", api.Limit("limit"), "done"])
    def test_switch(self, ask, models):
        for text in ["/use one", "first", "second", "/use two", "/model b", "/retry"]:
            bot.handle(text)
        self.assertEqual(bot.db["chats"]["1"], [["first","answer"], ["second","done"]])
        self.assertEqual(ask.call_args.args[0]["model"], "b")
        self.assertEqual([x["content"] for x in ask.call_args.args[1]], ["first","answer","second"])
        self.assertFalse(bot.db["pending"])
        bot.handle("/new")
        bot.handle("/retry")
        self.assertEqual(ask.call_count, 3)

    def test_context(self):
        self.assertEqual(bot.context([["x","y"*50000], ["z","a"]], "end", "pin")[0]["content"],
                         "Закреплённая заметка пользователя: pin\n\nz")
    def test_stream(self):
        self.assertEqual(api.stream([b'data: {"type":"response.output_text.delta","delta":"hi"}',
                                     b'data: {"type":"response.completed"}']), "hi")
        with self.assertRaises(api.Problem):
            api.stream([b'data: [DONE]'])
        with self.assertRaises(api.Limit):
            api.stream([b'data: {"type":"response.failed","response":{"error":{"code":"subscription_sharing_usage_limit_exceeded"}}}'])

    def test_grant(self):
        with self.assertRaises(api.Problem):
            api.credentials(dict(scope="openid"))

    @patch("bot.handle")
    def test_owner(self, handle):
        batch = [dict(update_id=i,message={"chat":{"type":typ,"id":uid},
                 "from":{"id":uid},"text":"hi"}) for i,(uid,typ) in enumerate(
                     [(5,"private"),(8,"group"),(8,"private")])]
        bot.db["owner"] = 8
        with patch("bot.telegram", side_effect=[{"username":"fake"},batch,KeyboardInterrupt]):
            with self.assertRaises(KeyboardInterrupt):
                bot.poll()
        handle.assert_called_once_with("hi")

    @patch("providers.get_json", return_value={"candidates":[{"content":{"parts":[{"text":"ok"}]}}]})
    def test_google(self, mock):
        a = dict(kind="gem", model="gemini-example", key="fake")
        self.assertEqual(api.ask(a, bot.context([["q","a"]],"next",""),bot.save),"ok")
        self.assertEqual(mock.call_args.args[1]["contents"][1]["role"],"model")

    @patch("providers.grant", return_value=dict(access_token="new",refresh_token="rotated",expires_in=3600))
    def test_refresh(self, grant):
        a = dict(kind="gpt",client="test",tokens=dict(scope=api.SCOPE+" resource.invoke",
                 expires=0,refresh_token="old"))
        self.assertEqual(api.headers(a,bot.save)["Authorization"], "Bearer new")
        self.assertEqual(a["tokens"]["refresh_token"], "rotated")
        bot.save.assert_called_once()
