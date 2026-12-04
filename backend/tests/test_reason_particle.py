"""검수 사유 문장의 조사(이/가)가 마지막 글자의 받침에 맞는지."""
import unittest

from app.core import verify


class ReasonParticleTest(unittest.TestCase):
    def test_iga_follows_final_consonant(self):
        self.assertEqual(verify._iga("주소 꼬리"), "가")  # 리: 받침 없음
        self.assertEqual(verify._iga("긴 숫자"), "가")  # 자: 받침 없음
        self.assertEqual(verify._iga("이메일 모양"), "이")  # 양: 받침 ㅇ
        self.assertEqual(verify._iga("호칭"), "이")  # 칭: 받침 ㅇ
        # 끝의 괄호 설명은 건너뛰고 그 앞 글자로 정한다
        self.assertEqual(verify._iga("주소처럼 보이는 글자 (○○로 12, 아파트 등)"), "가")
        self.assertEqual(verify._iga("abc"), "이")  # 한글이 아니면 기본값
        self.assertEqual(verify._iga(""), "이")

    def test_every_clue_label_reads_naturally(self):
        for code, label in verify.CLUE_LABELS.items():
            reason = verify._reason([verify.FLAG_EMPTY], [], 0.0, [code])
            self.assertEqual(
                reason,
                f"개인정보를 찾지 못했는데 {label}{verify._iga(label)} 있습니다. "
                "놓친 것이 없는지 확인해 주세요.",
            )

    def test_joined_labels_use_the_last_one(self):
        reason = verify._reason([verify.FLAG_EMPTY], [], 0.0, ["digits", "addr"])
        self.assertEqual(
            reason,
            "개인정보를 찾지 못했는데 전화·계좌번호 같은 긴 숫자 · "
            "주소처럼 보이는 글자 (○○로 12, 동·호, 아파트 등)가 있습니다. "
            "놓친 것이 없는지 확인해 주세요.",
        )


if __name__ == "__main__":
    unittest.main()
