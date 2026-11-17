"""The node gateway's schema, still in the shared node.ini."""

from pathlib import Path
import unittest

from pythia.interaction.node import config
from pythia.interaction.node.gateway import config as gateway_config

NAME = "acme-test.example.test"


class SettingsTests(unittest.TestCase):
    HOME = Path("/home/u")

    def parse(self, text: str) -> config.Settings:
        return config.parse(text, "t.ini", self.HOME, hostname="box-7.example.net")

    def test_the_settings_of_a_trial(self):
        settings = self.parse(f"[gateway]\nnames = {NAME}\n\n[acme]\ndirectory = "
                              "letsencrypt-staging\nagree = yes\ncloudflare = ~/tokens/cf\n")
        self.assertEqual(settings.gateway, gateway_config.Gateway((NAME,)))
        self.assertEqual(settings.acme, gateway_config.Acme(
            directory="https://acme-staging-v02.api.letsencrypt.org/directory",
            cloudflare="/home/u/tokens/cf", state="/home/u/.pythia/node/acme", agree=True))
        self.assertEqual(self.parse("[node]\nport = 1\n").gateway, None)

    def test_every_key_of_acme(self):
        settings = self.parse(
            "[gateway]\nnames = a.example.test\n  b.example.test\n[acme]\ndirectory = "
            "https://ca.example.net/dir\ncloudflare = /t\ncontact = mailto:a@example.net\n"
            "profile = tlsserver\nca_file = roots.pem\nstate = /s\n")
        self.assertEqual(settings.gateway.names, ("a.example.test", "b.example.test"))
        self.assertEqual(settings.acme, gateway_config.Acme(
            "https://ca.example.net/dir", "/t", "/s", False, ("mailto:a@example.net",),
            "tlsserver", "/home/u/roots.pem"))

    def test_old_https_is_an_alias_not_a_second_gateway(self):
        self.assertEqual(self.parse(f"[https]\nnames = {NAME}\n"),
                         self.parse(f"[gateway]\nnames = {NAME}\n"))
        for first, second in (("gateway", "https"), ("https", "gateway"),
                              ("gateway", "gateway "), ("https", "https ")):
            with self.subTest(first=first, second=second), self.assertRaises(config.Invalid):
                self.parse(f"[{first}]\nnames = {NAME}\n[{second}]\nnames = {NAME}\n")

    def test_neither_gateway_nor_acme_is_required_by_the_local_node(self):
        for text in ("", "[node]\nport = 0\n", "[remote sim]\n"):
            settings = self.parse(text)
            self.assertIsNone(settings.gateway)
            self.assertIsNone(settings.acme)

    def test_malformed_directory_urls_are_settings_errors(self):
        for url in ("https://[", "https://ca.test:bad/dir", "https://ca.test:0/dir",
                    "https://u:p@ca.test/dir", "https://ca.test/dir#fragment"):
            with self.subTest(url=url), self.assertRaises(config.Invalid):
                self.parse(f"[acme]\ndirectory = {url}\ncloudflare = token\n")

    def test_what_isnt_a_setting(self):
        acme = "[acme]\ndirectory = letsencrypt\ncloudflare = f\n"
        for text, why in (
                ("[gateway]\n", "[gateway]: give names = NAME ..., the names of the gateway's "
                              "certificate"),
                ("[gateway]\nnames = a.box-7.example.test\n", "[gateway] names: "
                 "'a.box-7.example.test' holds this machine's hostname, which stays out of "
                 "DNS: give a name without it"),
                ("[gateway]\nnames = xbox-7y.example.test\n", "[gateway] names: "
                 "'xbox-7y.example.test' holds this machine's hostname, which stays out of "
                 "DNS: give a name without it"),
                ("[gateway]\nnames = A.example.test\n", "[gateway] names: 'A.example.test' isn't "
                                                      "in lowercase"),
                ("[gateway]\nnames = *.example.test\n", "[gateway] names: '*.example.test' is a "
                 "wildcard, which the gateway's certificate doesn't take"),
                ("[gateway]\nnames = a.example.test.\n", "[gateway] names: 'a.example.test.' "
                                                       "ends with a dot: give it without"),
                ("[gateway]\nnames = 192.0.2.1\n", "[gateway] names: '192.0.2.1' is an address, "
                                                 "not a name"),
                ("[gateway]\nnames = test\n", "[gateway] names: 'test' isn't a domain's name, of "
                                            "two labels or more"),
                ("[gateway]\nnames = -a.example.test\n", "[gateway] names: '-a.example.test' has "
                 "a label, '-a', that isn't 1 to 63 letters, digits and '-', from a letter or a "
                 "digit to one"),
                ("[gateway]\nnames = é.example.test\n", "[gateway] names: 'é.example.test' isn't "
                                                      "ASCII: give an IDN by its xn-- form"),
                ("[gateway]\nnames = a.example.test a.example.test\n", "[gateway] names: "
                 "a.example.test is given twice"),
                ("[gateway]\nnames = " + " ".join(f"n{i}.example.test" for i in range(11))
                 + "\n", "[gateway] names: give 10 names at most"),
                ("[gateway]\nnames = a.example.test\nlisten = 1\n", "[gateway] has no listen: its "
                                                                  "keys are names"),
                ("[gateway]\nnames = a.example.test\n[https ]\nnames = b.example.test\n",
                 "[https ]: [gateway] (or its [https] alias) comes twice"),
                ("[acme]\ncloudflare = f\n", "[acme]: give directory = ..., letsencrypt, "
                 "letsencrypt-staging or a directory's https:// URL"),
                ("[acme]\ndirectory = letsencrypt\n", "[acme]: give cloudflare = ..., the file "
                                                      "of a Cloudflare API token"),
                ("[acme]\ndirectory = http://example.test/d\ncloudflare = f\n",
                 "[acme] directory: 'http://example.test/d': give letsencrypt, "
                 "letsencrypt-staging, or the https:// URL of a CA's directory"),
                (acme + "agree = true\n", "[acme] agree: give yes, which agrees to the CA's "
                                          "terms"),
                (acme + "contact = a@example.net\n", "[acme] contact: 'a@example.net' isn't a "
                                                     "mailto:ADDRESS"),
                (acme + "profile = a b\n", "[acme] profile: 'a b' isn't a profile's name"),
                (acme + "zone = 0123\n", "[acme] has no zone: its keys are directory, agree, "
                 "cloudflare, contact, profile, ca_file and state")):
            with self.subTest(text=text):
                with self.assertRaises(config.Invalid) as caught:
                    self.parse(text)
                self.assertEqual(str(caught.exception), f"t.ini: {why}")


if __name__ == "__main__":
    unittest.main()
