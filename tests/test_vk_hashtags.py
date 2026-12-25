import unittest

from vk_hashtags import VK_SERVICE_TAGS, adapt_vk_service_hashtags


class VKHashtagTests(unittest.TestCase):
    def test_exact_allowlist(self):
        expected = {
            "#сниму_гнездышко",
            "#сниму_гнездышко_комната",
            "#сниму_гнездышко_студия",
            "#сниму_гнездышко_1шка",
            "#сниму_гнездышко_2шка",
            "#сниму_гнездышко_3шка",
            "#сниму_гнездышко_4шка",
            "#сниму_гнездышко_дети",
            "#сниму_гнездышко_питомец",
            "#сдаю_гнездышко",
            "#сдаю_гнездышко_комната",
            "#сдаю_гнездышко_студия",
            "#сдаю_гнездышко_1шка",
            "#сдаю_гнездышко_2шка",
            "#сдаю_гнездышко_3шка",
            "#сдаю_гнездышко_питомец",
            "#сдаю_гнездышко_дети",
            "#подселение_гнездышко",
            "#компаньон_гнездышко",
            "#сосед_гнездышко",
            "#доверительноеуправление",
            "#проверено",
        }
        self.assertEqual(VK_SERVICE_TAGS, expected)
        for tag in expected:
            with self.subTest(tag=tag):
                self.assertEqual(adapt_vk_service_hashtags(
                    tag + "@yuytnoe_gnezdishko"
                ), tag)

    def test_case_position_and_punctuation_preserved(self):
        original = "Текст🙂\n(#СНИМУ_ГНЕЗДЫШКО_1ШКА@Yuytnoe_Gnezdishko),\n#Проверено@yuytnoe_gnezdishko!\tконец"
        expected = "Текст🙂\n(#СНИМУ_ГНЕЗДЫШКО_1ШКА),\n#Проверено!\tконец"
        self.assertEqual(adapt_vk_service_hashtags(original), expected)
        self.assertIn("@Yuytnoe_Gnezdishko", original)

    def test_unrelated_hashtags_mentions_and_link_unchanged(self):
        text = (
            "#сдаю_гнездышко_4шка@yuytnoe_gnezdishko "
            "#проверено@other #проверен@yuytnoe_gnezdishko "
            "#неизвестно@yuytnoe_gnezdishko #сниму_гнездышко "
            "https://vk.com/yuytnoe_gnezdishko @yuytnoe_gnezdishko "
            "email@yuytnoe_gnezdishko "
            "https://example.com/#проверено@yuytnoe_gnezdishko "
            "https://example.com/?q=#проверено@yuytnoe_gnezdishko"
        )
        self.assertEqual(adapt_vk_service_hashtags(text), text)

    def test_not_partial_token_or_username(self):
        text = (
            "abc#проверено@yuytnoe_gnezdishko "
            "##проверено@yuytnoe_gnezdishko "
            "@#проверено@yuytnoe_gnezdishko "
            "#проверено_доп@yuytnoe_gnezdishko "
            "#проверено@yuytnoe_gnezdishko_extra "
            "#проверено@yuytnoe_gnezdishko2 "
            "#проверено@yuytnoe_gnezdishkoя "
            "#проверено@yuytnoe_gnezdishko@other "
            "#проверено@yuytnoe_gnezdishko.other "
            "#проверено@yuytnoe_gnezdishKo"
        )
        self.assertEqual(adapt_vk_service_hashtags(text), text)

    def test_no_extra_whitespace_or_relocation_and_idempotent(self):
        text = "#проверено@yuytnoe_gnezdishko\n\nТекст\n#сдаю_гнездышко@yuytnoe_gnezdishko  "
        expected = "#проверено\n\nТекст\n#сдаю_гнездышко  "
        self.assertEqual(adapt_vk_service_hashtags(text), expected)
        self.assertEqual(adapt_vk_service_hashtags(expected), expected)
        self.assertEqual(adapt_vk_service_hashtags(""), "")


if __name__ == "__main__":
    unittest.main()
