"""SteamMate Flask 앱."""

from flask import Flask, jsonify, render_template, request

from . import api, content, db

app = Flask(__name__)
api.init_app(app)


@app.context_processor
def inject_site():
    return {"github_url": content.GITHUB_URL}


@app.get("/")
def index():
    return render_template(
        "home.html",
        hero_games=content.HERO_GAMES,
        stats=content.DATASET_STATS,
        weights=content.ALGORITHM_WEIGHTS,
    )


@app.get("/match")
def match_page():
    # 게임 입력 화면. ?demo=1 은 체험 데이터 불러오기 요청이다.
    return render_template(
        "match.html",
        demo_requested=request.args.get("demo") == "1",
        demo_nickname=content.DEMO_NICKNAME,
        demo_games=content.DEMO_GAMES,
    )


@app.get("/match/results")
def match_results_page():
    # 메이트 추천 결과 화면. 입력/요청/결과 상태는 브라우저 sessionStorage 로 관리한다.
    return render_template("results.html")


@app.get("/mates/<int:user_id>")
def mate_profile_page(user_id):
    # 메이트 상세 프로필. 매칭 결과와 W2 데이터는 브라우저에서 sessionStorage/API 로 불러온다.
    return render_template("mate_profile.html", user_id=user_id)


@app.get("/mates/<int:user_id>/recommendations")
def mate_recommendations_page(user_id):
    # 함께 즐길 게임 추천. W4~W6 결과는 브라우저에서 탭별로 불러온다.
    return render_template("mate_recommendations.html", user_id=user_id)


@app.get("/api/health")
def health():
    database = db.check_connection()
    status = 200 if database["connected"] else 503
    return jsonify({"flask": "ok", "database": database}), status


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
