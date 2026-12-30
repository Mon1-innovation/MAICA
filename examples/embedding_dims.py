# 阶段性结论（2026-12-21，Qwen3-Embedding-8B）
# 暂时保留 MAICA_EMBEDDING_DIMS=4096。当前内存开销可接受，4096 维在初排上仍有优势。
# 常规组 128 题中，4096 / 2048 / 1536 维的首位命中数分别为 114 / 109 / 108。
# 三种维度重排后 Top2 命中数相同（常规组 125/128，压力组 195/248）。
# 上述数字来自加入节日归档与生日回归问题之前的题集。
# 向量按内容去重。定时任务每小时检查一次，移除超过 MAICA_ROTATE_VECTOR 保留期
# （默认 168 小时）未更新的用户存档所持有的引用，并回收不再被引用的向量。
#
# 后续调整维度时的迁移步骤
# 1. 确认模型支持目标维度，复跑常规和压力测试。Milvus 向量字段维度固定，改配置重启不会重跑历史迁移。
# 2. 参照 maica/initializer/migrations/migration_5.py，用目标维度新建 Milvus 集合及 HNSW/COSINE
#    索引，保留旧集合以便回滚。SQL 的 persistents 和 vector_references 无需清空或重建。
# 3. 用目标维度重新编码原文并写入新集合。用户存档也可在下次检索时按需补齐，启用 ZSCO 时
#    由启动流程重新导入示例。切换时同步更新 MAICA_EMBEDDING_DIMS 和 MAICA_MILVUS_COLL。
# 4. 重启服务，核对向量维度、存档引用和实际检索结果，验证通过后再清理旧集合。

"""Manual MFocus retrieval check. From the repo root, run
python -m examples.embedding_dims [--stress] [--rerank]

Uses synthetic saves and the configured model endpoints. No maica.init(),
database access, or changes to the runtime configuration. Requires NumPy.

Hit columns count questions whose tagged fact survives cosine >= 0.45 and
the indicated rank cutoff. re@2 counts hits after reranking (score >= 0.5).
lost/gain compare those hits with 4096. neg counts unanswerable questions
returning any result. KiB covers one float32 vector, excluding index overhead.
"""

import argparse
import json
import os
from contextlib import ExitStack
from functools import cache
from pathlib import Path

import numpy as np
from dotenv import dotenv_values
from openai import OpenAI

from maica.maica_utils import FullSocketsContainer, SessionPersistent


# Each fragment identifies one bilingual fact in the synthetic save. Questions
# are written independently of the ranking, including first-person paraphrases.
CASES = [
    ("珊瑚棕", "莫妮卡的发色是什么？", "What color is Monika's hair?"),
    ("发带", "莫妮卡头上戴的是什么？", "What does Monika wear in her hair?"),
    ("长袜", "莫妮卡的鞋子是什么颜色的？", "What do Monika's shoes look like?"),
    ("生日是9月", "莫妮卡哪天过生日？", "When was Monika born?"),
    ("自信", "莫妮卡对自己有信心吗？", "Does Monika believe in herself?"),
    ("擅长运动", "莫妮卡的体育怎么样？", "Is Monika athletic?"),
    ("为别人着想", "莫妮卡会顾及他人的感受吗？", "Is Monika considerate of others?"),
    ("翡翠绿", "莫妮卡瞳孔的颜色", "What shade are Monika's eyes?"),
    ("最喜欢的日子", "莫妮卡最爱过什么节？", "Which holiday is Monika's favorite?"),
    ("季节", "莫妮卡喜欢一年里的哪个季节？", "What season does Monika like best?"),
    ("素食", "莫妮卡为什么不吃肉？", "Why does Monika avoid eating meat?"),
    ("女高中生", "莫妮卡在学校的成绩好吗？", "How good are Monika's grades?"),
    ("写诗", "莫妮卡喜欢创作什么文学作品？", "What does Monika like to write?"),
    ("钢琴", "莫妮卡会演奏哪种乐器？", "Which instrument does Monika play?"),
    ("对于编程", "莫妮卡懂写代码吗？", "Can Monika code?"),
    ("哲学", "莫妮卡对哲学感兴趣吗？", "Is Monika into philosophy?"),
    ("喜欢猫", "莫妮卡喜欢什么小动物？", "What animal does Monika like?"),
    ("星空", "莫妮卡喜欢在夜晚仰望什么？", "Does Monika like stargazing?"),
    ("纸杯蛋糕", "莫妮卡爱吃哪些甜点？", "Which sweets does Monika enjoy?"),
    ("咖啡", "莫妮卡平时常喝什么？", "What does Monika usually drink?"),
    ("开放世界", "莫妮卡不喜欢哪类电子游戏？", "What kind of video games does Monika dislike?"),
    ("音乐会", "莫妮卡喜欢现场听音乐吗？", "Would Monika enjoy a concert?"),
    ("低沉", "我心情不好的时候莫妮卡会怎么做？", "How does Monika respond when I feel down?"),
    ("副部长", "谁是文学部的副手？", "Who is second in command at the literature club?"),
    ("抑郁", "纱世里活泼的外表下藏着什么？", "What condition does Sayori struggle with?"),
    ("傲娇", "夏树是什么性格？", "What is Natsuki like as a person?"),
    ("优里性格", "优里善于社交吗？", "Is Yuri outgoing or reserved?"),
    ("浮空岛", "谁设计了浮空岛？", "Who made the floating islands?"),
    ("游戏中的许多功能", "在哪里更改游戏本身的设置？", "Where can I toggle game features?"),
    ("人工智能项目", "MAICA的最终目的是什么？", "What's the goal of MAICA?"),
    ("四季如春", "天堂树林的气候怎么样？", "What is the weather like in the heaven forest?"),
    ("DCC", "哪里能找到心跳文学部的论坛？", "Where can I find a forum for DDLC?"),
    ("HeavenForest.sce", "怎么关闭天堂树林背景？", "How can I disable the heaven forest?"),
    ("独立训练", "MAICA是否使用商业模型？", "Does MAICA rely on commercial AI?"),
    ("真名是", "用户的真实姓名", "What is the player's real name?"),
    ("{player_name}的生日是", "我的出生日期是什么？", "When is my birthday?"),
    ("{player_name}的生日是", "你还记得我的生日吗？", "Do you remember my birthday?"),
    ("最近给{player_name}庆祝了生日", "莫妮卡最近陪我过生日了吗？", "Did Monika recently celebrate my birthday with me?"),
    ("住在Hangzhou", "用户的所在地区", "Which city do I live in?"),
    ("都喜欢雨", "下雨天我们俩都喜欢吗？", "Do we both enjoy rainy days?"),
    ("画过", "我给莫妮卡画过画像吗？", "Have I ever drawn Monika?"),
    ("一起看过雪", "我们有没有一起赏过雪？", "Have we seen snow together?"),
    ("誓约戒指", "我们戴过什么定情信物？", "Do we have matching rings?"),
    ("最近一起过了圣诞节", "我们最近一起过圣诞了吗？", "Have we spent Christmas together recently?"),
    ("一起过了2次圣诞节", "我们一起过了几个圣诞节？", "How many Christmases have we spent together?"),
    ("一起过情人节", "我跟莫妮卡一起过过情人节吗？", "Have we celebrated Valentine's Day together?"),
    ("恐怖作品", "用户对恐怖片的态度", "Do I enjoy horror movies?"),
    ("说唱", "我平常听不听说唱音乐？", "Am I a fan of rap?"),
    ("摇滚", "玩家对摇滚乐的喜好", "Does the player like rock music?"),
    ("喜欢爵士", "用户爱听爵士吗？", "Do I like listening to jazz?"),
    ("会爵士", "我会不会演奏爵士？", "Can I play jazz?"),
    ("日语", "我能用日文交流吗？", "Can I speak Japanese?"),
    ("的眼睛是", "玩家的眼睛是什么颜色？", "What is my eye color?"),
    ("厘米", "我身高多少？", "How tall am I?"),
    ("住在内陆", "我家离海边近吗？", "Do I live near the coast?"),
    ("半球", "玩家住在赤道哪一侧？", "Which hemisphere do I live in?"),
    ("快餐", "我吃快餐的频率", "How often do I have fast food?"),
    ("网球", "用户爱打网球吗？", "Do I enjoy tennis?"),
    ("冥想", "我有没有冥想的习惯？", "Have I ever meditated?"),
    ("吸烟", "用户抽不抽烟？", "Does the player smoke?"),
    ("驾照", "我拿到驾驶证了吗？", "Do I have a driver's license?"),
    ("志愿者", "我做过义工吗？", "Have I done volunteer work?"),
    ("兄弟姐妹", "我是独生子女吗？", "Am I an only child?"),
    ("游乐园", "我以前去没去过游乐场？", "Have I ever visited an amusement park?"),
    ("编程基础", "我学过写程序吗？", "Do I know how to code?"),
    ("桌游", "玩家喜欢玩桌面游戏吗？", "Do I like board games?"),
    ("健身", "我经常去健身房吗？", "How often do I work out?"),
]

NEGATIVES = [
    ("莫妮卡的血型是什么？", "What is Monika's blood type?"),
    ("我喜欢哪种茶？", "What is my favorite tea?"),
    ("莫妮卡的手机是什么型号？", "What phone model does Monika own?"),
    ("我的鞋码是多少？", "What shoe size do I wear?"),
    ("夏树的生日是哪天？", "When is Natsuki's birthday?"),
    ("优里养了什么宠物？", "What pet does Yuri have?"),
    ("我的小学叫什么名字？", "What was the name of my elementary school?"),
    ("我的职业是什么？", "What do I do for a living?"),
    ("上次看的是哪部电影？", "What was the last movie we watched?"),
    ("下周的航班几点起飞？", "When does next week's flight depart?"),
    ("火星有几颗卫星？", "How many moons does Mars have?"),
    ("怎么修理漏水的龙头？", "How do I fix a leaky faucet?"),
]


def additions(lang):
    """300 near-duplicates. Test one in five, balanced across names and hobbies."""
    if lang == "zh":
        names = "小晴 阿树 阿川 小宇 小优 阿明 小方 阿文 小林 小叶 小江 小安 小雪 小星 小南 阿月 阿枫 小乔 小田 阿晨"
        hobbies = "听爵士乐 踢足球 写诗 烘焙 弹钢琴 打网球 看动漫 滑雪 登山 游泳 画画 健身 练瑜伽 玩桌游 拍照"
    else:
        names = "Ivy Sam Robin Amy Lily Jeff Jay Jack Leo Paul Lee May John Zoe Jill Emma Nora Luna Chris Ben"
        hobbies = (
            "jazz soccer poetry baking piano tennis anime skiing climbing "
            "swimming painting fitness yoga chess photography"
        )
    for i, name in enumerate(names.split()):
        for j, hobby in enumerate(hobbies.split()):
            likes = (i + j) % 2 == 0
            if lang == "zh":
                doc = f"{name}{'喜欢' if likes else '不喜欢'}{hobby}。"
                question = f"{name}对{hobby}感兴趣吗？"
            else:
                doc = f"{name} {'likes' if likes else 'dislikes'} {hobby}."
                question = f"Is {name} interested in {hobby}?"
            yield doc, question if (i + j) % 5 == 0 else None


def sample(lang, stress=False):
    save = SessionPersistent(fsc=FullSocketsContainer())
    extra = dict(additions(lang)) if stress else {}
    yes = """added_custom_bgm likes_rain drawn_art shared_appearance would_like_mt_peak gets_snow wearsRing
             read_yellow_wp listened_to_grad_speech liked_grad_speech would_come_to_spaceroom love_yourself
             like_mint_ice_cream like_rock_n_roll like_jazz like_orchestral_music plays_instrument lang_other
             lang_jpn units_height_metric live_in_city eat_fast_food like_playing_sports meditates watch_mangime
             donate_charity volunteer_charity have_fam have_fam_sibs fam_like_monika gone_to_prom
             has_been_to_amusement_park likes_travelling has_friends has_code_experience likes_poetry works_out
             likes_nature"""
    no = """religious likes_horror likes_spoops like_rap like_vocaloids play_jazz live_near_beach
            live_south_hemisphere drinks_soda like_playing_tennis see_therapist do_smoke driving_can_drive
            have_fam_mess feels_lonely_sometimes owns_car likes_board_games"""
    save.load(
        {
            **{"_mas_pm_" + key: True for key in yes.split()},
            **{"_mas_pm_" + key: False for key in no.split()},
            "mas_player_additions": list(extra),
            "mas_playername": "Alex",
            "mas_geolocation": "Hangzhou",
            "mas_player_bday": [2000, 4, 16],
            "mas_affection": 500,
            "_mas_pm_height": 172,
            "_mas_pm_eye_color": "棕色" if lang == "zh" else "brown",
            "_mas_pm_hair_color": "黑色" if lang == "zh" else "black",
            "_mas_d25_spent_d25": True,
            "_mas_f14_spent_f14": False,
            "_mas_player_bday_spent_time": True,
            "_mas_bday_said_happybday": False,
            "_mas_history_archives": {"2024": {"d25.actions.spent_d25": True}},
        }
    )
    facts = save._conclude_basic_sf("pers", lang) + save._conclude_suppl_sf()
    docs = sorted(save.form_info("pers", lang))
    questions, targets = [], []
    for marker, zh, en in CASES:
        matches = [f.to_str(lang) for f in facts if marker in f.zh]
        if len(matches) != 1:
            raise ValueError(f"Expected one fact for {marker!r}, found {len(matches)}")
        questions.append(zh if lang == "zh" else en)
        targets.append(docs.index(matches[0]))
    for doc, question in extra.items():
        if question:
            questions.append(question)
            targets.append(docs.index(doc))
    questions.extend(zh if lang == "zh" else en for zh, en in NEGATIVES)
    return docs, questions, np.array(targets), save.form_info("temp", lang)


def embed(client, model, inputs, dims, extra):
    rows = []
    for start in range(0, len(inputs), 32):
        batch = inputs[start:start + 32]
        response = client.embeddings.create(**(extra | {"model": model, "input": batch, "dimensions": dims}))
        data = sorted(response.data, key=lambda item: item.index)
        if [item.index for item in data] != list(range(len(batch))):
            raise ValueError("Missing or duplicate embedding indices")
        rows.extend(item.embedding for item in data)
    vectors = np.asarray(rows, dtype=np.float32)
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    if vectors.shape != (len(inputs), dims) or not np.all(np.isfinite(norms) & (norms > 0)):
        raise ValueError(f"Invalid {dims}-dimensional embeddings, got {vectors.shape}")
    return vectors / norms


def evaluate(scores, targets):
    # One query per call in MFocus. Only the first len(targets) queries have a gold fact.
    order = np.argsort(-scores, axis=1, kind="stable")[:, :10]
    adopted = np.where(np.take_along_axis(scores, order, axis=1) >= 0.45, order, -1)
    matches = adopted[:len(targets)] == targets[:, None]
    hits = [matches[:, :k].any(axis=1) for k in (1, 5, 10)]
    negatives = (adopted[len(targets):, 0] != -1).sum()
    return hits, negatives, adopted


def connect(env, kind, stack):
    key = f"MAICA_{kind}_"
    if not env.get(key + "ADDR"):
        raise SystemExit(f"Missing {key}ADDR")
    client = stack.enter_context(OpenAI(base_url=env[key + "ADDR"], api_key=env.get(key + "KEY") or "-"))
    model = env.get(key + "CHOICE") or client.models.list().data[0].id
    print(kind, model)
    return client, model, json.loads(env.get(key + "EXTRA") or "{}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stress", action="store_true", help="Add 300 similar facts and 60 questions per language")
    parser.add_argument("--rerank", action="store_true", help="Call the configured reranker for each candidate set")
    args = parser.parse_args()
    env = dotenv_values(Path(__file__).resolve().parents[1] / "maica" / ".env") | os.environ
    with ExitStack() as stack:
        client, model, extra = connect(env, "EMBEDDING", stack)
        if args.rerank:
            reranker, rank_model, params = connect(env, "RERANKING", stack)

            @cache
            def rerank(query, documents):
                body = params | {"model": rank_model, "query": query, "documents": list(documents), "top_n": 2}
                response = reranker.post("rerank", cast_to=dict[str, object], body=body)
                return {r["document"]["text"] for r in response["results"] if r["relevance_score"] >= 0.5}

        for lang in ("zh", "en"):
            docs, queries, targets, temp = sample(lang, args.stress)
            print(f"{lang}  docs={len(docs)}  positives={len(targets)}  negatives={len(NEGATIVES)}")
            header = "dims\tKiB\thit@1\thit@5\thit@10\tlost10\tgain10\tneg10"
            print(header + ("\tre@2\tlost2\tgain2\tneg2" if args.rerank else ""))
            for dims in (4096, 2048, 1536):
                vectors = embed(client, model, docs + queries, dims, extra)
                scores = vectors[len(docs):] @ vectors[:len(docs)].T
                hits, negatives, adopted = evaluate(scores, targets)
                if dims == 4096:
                    baseline = hits[-1]
                lost = (baseline & ~hits[-1]).sum()
                gained = (~baseline & hits[-1]).sum()
                row = [dims, vectors[0].nbytes // 1024, *(h.sum() for h in hits), lost, gained, negatives]
                if args.rerank:
                    # Like filter_reranker, merge the temporary save before calling /rerank.
                    results = []
                    for query, indices in zip(queries, adopted):
                        candidates = temp | {docs[i] for i in indices if i >= 0}
                        results.append(rerank(query, tuple(sorted(candidates))) if candidates else set())
                    final = np.array([docs[i] in result for i, result in zip(targets, results)])
                    if dims == 4096:
                        reference = final
                    false_hits = sum(bool(result) for result in results[len(targets):])
                    row.extend([final.sum(), (reference & ~final).sum(), (~reference & final).sum(), false_hits])
                print(*row, sep="\t")


if __name__ == "__main__":
    main()
