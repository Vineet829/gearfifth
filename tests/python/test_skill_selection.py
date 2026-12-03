from gearfifth.skills import load_skills


def add(folder, directory, name, body):
    path = folder / ".gearfifth" / "skills" / directory / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(f"---\nname: {name}\ndescription: Read local metadata\n---\n{body}")


def test_conflicting_personal_alias_reserves_the_name(tmp_path):
    home, work = tmp_path / "home", tmp_path / "work"
    add(home, "a", "audit", "first personal instructions")
    add(home, "b", "audit", "second personal instructions")
    add(work, "audit", "audit", "project instructions")
    add(work, "other", "other", "valid unrelated instructions")
    result = load_skills(work, home)
    assert [s["name"] for s in result["skills"]] == ["other"]
    assert result["ambiguous"] == ["audit"]
    assert any("ambiguous" in w and "'a'" in w and "'b'" in w for w in result["warnings"])


def test_project_alias_conflict_is_irrelevant_when_a_personal_skill_wins(tmp_path):
    home, work = tmp_path / "home", tmp_path / "work"
    add(home, "personal", "Audit", "expected")
    add(work, "team", "audit", "project one")
    add(work, "review", "audit", "project two")
    result = load_skills(work, home)
    assert [(s["name"], s["body"]) for s in result["skills"]] == [("Audit", "expected")]
    assert not any("ambiguous" in w for w in result["warnings"])


def test_clipping_notice_is_bounded_to_three_names(tmp_path):
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    for i in range(55):
        name = f"entry{i:02}"
        add(work, name, name, "body")
    result = load_skills(work, home)
    assert len(result["skills"]) == 50
    assert (
        result["omitted_notice"]
        == "Skill catalogue left out 5 names (entry50, entry51, entry52, …)"
    )
