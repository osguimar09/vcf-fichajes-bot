import types
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

import monitor


def _fake_media(media_url=None, url="https://t.co/abc123", mtype="photo"):
    return types.SimpleNamespace(media_url=media_url, url=url, type=mtype)


def _fake_tweet(
    media=None,
    retweeted_tweet=None,
    quote=None,
    thumbnail_url=None,
    binding_values=None,
    article=None,
):
    return types.SimpleNamespace(
        media=media or [],
        retweeted_tweet=retweeted_tweet,
        quote=quote,
        thumbnail_url=thumbnail_url,
        _binding_values=binding_values,
        article=article,
    )


class TestImageSupport(unittest.TestCase):
    def test_direct_tweet_photos_and_ignores_tco(self):
        tw = _fake_tweet(
            media=[
                _fake_media("https://pbs.twimg.com/media/one.jpg"),
                _fake_media(None, url="https://t.co/notanimage"),
                _fake_media("https://pbs.twimg.com/media/two.png"),
            ]
        )
        imgs = monitor.extract_tweet_images(tw)
        self.assertEqual(
            imgs,
            [
                {"url": "https://pbs.twimg.com/media/one.jpg", "is_video": False},
                {"url": "https://pbs.twimg.com/media/two.png", "is_video": False},
            ],
        )

    def test_retweet_extracts_original_tweet_images(self):
        original = _fake_tweet(
            media=[_fake_media("https://pbs.twimg.com/media/ilias.jpg")]
        )
        rt = _fake_tweet(media=[], retweeted_tweet=original)

        imgs = monitor.extract_tweet_images(rt)
        self.assertEqual(
            imgs,
            [{"url": "https://pbs.twimg.com/media/ilias.jpg", "is_video": False}],
        )

    def test_quote_tweet_and_video_thumbnail(self):
        quoted = _fake_tweet(
            media=[
                _fake_media(
                    "https://pbs.twimg.com/ext_tw_video_thumb/123.jpg",
                    mtype="video",
                )
            ]
        )
        tw = _fake_tweet(media=[], quote=quoted)

        imgs = monitor.extract_tweet_images(tw)
        self.assertEqual(
            imgs,
            [
                {
                    "url": "https://pbs.twimg.com/ext_tw_video_thumb/123.jpg",
                    "is_video": True,
                }
            ],
        )

    def test_card_and_article_images(self):
        tw_card = _fake_tweet(
            binding_values={
                "summary_photo_image_original": {
                    "image_value": {"url": "https://pbs.twimg.com/card_img/999.jpg"}
                }
            }
        )
        self.assertEqual(
            monitor.extract_tweet_images(tw_card),
            [{"url": "https://pbs.twimg.com/card_img/999.jpg", "is_video": False}],
        )

        tw_article = _fake_tweet(
            article=types.SimpleNamespace(
                cover_image_url="https://pbs.twimg.com/media/cover.jpg"
            )
        )
        self.assertEqual(
            monitor.extract_tweet_images(tw_article),
            [{"url": "https://pbs.twimg.com/media/cover.jpg", "is_video": False}],
        )

    def test_rss_image_extraction(self):
        xml_media = """
        <item xmlns:media="http://search.yahoo.com/mrss/">
          <title>Noticia VCF</title>
          <media:content url="https://tribunadeportivavalencia.com/img/foto.jpg" medium="image" />
        </item>
        """
        entry1 = ET.fromstring(xml_media)
        self.assertEqual(
            monitor.extract_rss_images(entry1),
            [
                {
                    "url": "https://tribunadeportivavalencia.com/img/foto.jpg",
                    "is_video": False,
                }
            ],
        )

        xml_html = """
        <item>
          <title>Noticia VCF 2</title>
          <description><![CDATA[<p>Texto</p><img src="https://tribunadeportivavalencia.com/img/inline.png" />]]></description>
        </item>
        """
        entry2 = ET.fromstring(xml_html)
        self.assertEqual(
            monitor.extract_rss_images(entry2),
            [
                {
                    "url": "https://tribunadeportivavalencia.com/img/inline.png",
                    "is_video": False,
                }
            ],
        )

    def test_email_embeds_cid_and_falls_back_to_url(self):
        fake_jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 32
        items = [
            {
                "kind": "twitter",
                "source": "@Generaldepie_",
                "title": "",
                "text": "🔁 RT · Noticia con foto y vídeo",
                "when": "27/12/2026 12:00",
                "url": "https://x.com/Generaldepie_/status/12345",
                "images": [
                    {"url": "https://pbs.twimg.com/media/ok.jpg", "is_video": False},
                    {"url": "https://pbs.twimg.com/media/fail.jpg", "is_video": True},
                ],
            }
        ]

        def fake_fetch(url):
            if url.endswith("ok.jpg"):
                return fake_jpeg, "jpeg"
            return None

        with patch.object(monitor, "fetch_image_bytes", side_effect=fake_fetch):
            msg = monitor.build_email_message(
                items=items,
                subject="Test VCF",
                gmail_user="bot@example.com",
                email_to="oscar@example.com",
                inline_images=True,
            )

        self.assertEqual(msg.get_content_subtype(), "related")
        parts = list(msg.walk())
        image_parts = [p for p in parts if p.get_content_maintype() == "image"]
        self.assertEqual(len(image_parts), 1)
        self.assertEqual(image_parts[0]["Content-ID"], "<vcf_img_0@monitor>")

        html_parts = [p for p in parts if p.get_content_type() == "text/html"]
        self.assertEqual(len(html_parts), 1)
        html_text = html_parts[0].get_payload(decode=True).decode("utf-8")
        self.assertIn('src="cid:vcf_img_0@monitor"', html_text)
        self.assertIn('src="https://pbs.twimg.com/media/fail.jpg"', html_text)
        self.assertIn("Miniatura de vídeo/GIF", html_text)


if __name__ == "__main__":
    unittest.main()
