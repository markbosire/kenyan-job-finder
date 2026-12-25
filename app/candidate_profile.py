"""Fictional placeholder candidate profile for AI-assisted applications.

PLACEHOLDER / FICTIONAL DATA ONLY
=================================
Everything in ``CANDIDATE_PROFILE`` below describes a made-up person
("Amina Wanjiku") and made-up employers, schools, metrics and credentials.
It exists purely so the per-job CV, cover letter and email generator has a
realistic baseline to tailor from. Replace the values in this single module
with the real candidate's details before using generated documents for real
applications.

The profile is deliberately the ONLY source of facts the LLM is allowed to
use. Tailoring may reorder/emphasise skills and experience to match a job,
but must never invent employers, degrees, certifications, dates or metrics.
"""

from __future__ import annotations

import json

# Clearly flag the placeholder nature for API/UI consumers and tests.
IS_FICTIONAL_PLACEHOLDER = True
DISCLAIMER = (
    "Fictional placeholder candidate profile for demo/testing. "
    "Replace with the real candidate's details in app/candidate_profile.py."
)

CANDIDATE_PROFILE = {
    "is_fictional_placeholder": IS_FICTIONAL_PLACEHOLDER,
    "disclaimer": DISCLAIMER,
    "full_name": "Amina Wanjiku",
    "headline": "Full-Stack Software Engineer",
    "location": "Nairobi, Kenya",
    "email": "amina.wanjiku@example.com",
    "phone": "+254 712 345 678",
    "linkedin": "linkedin.com/in/amina-wanjiku-example",
    "github": "github.com/amina-wanjiku-example",
    "summary": (
        "Full-stack software engineer with 5+ years of experience designing, "
        "building and maintaining web applications and REST APIs for Kenyan "
        "fintech and agritech companies. Strong in Python (Flask, Django, "
        "FastAPI), JavaScript/TypeScript (React, Node.js), PostgreSQL and AWS. "
        "Known for writing clean, tested code, improving API performance and "
        "working closely with product and design teams to ship reliable software."
    ),
    "skills": {
        "Languages": ["Python", "JavaScript", "TypeScript", "SQL", "HTML5", "CSS3"],
        "Frameworks": ["Flask", "Django", "FastAPI", "React", "Node.js", "Express"],
        "Databases": ["PostgreSQL", "MySQL", "SQLite", "Redis"],
        "Cloud & DevOps": [
            "AWS (EC2, S3, RDS, Lambda)",
            "Docker",
            "GitHub Actions",
            "Nginx",
            "Linux",
        ],
        "Testing & Practices": [
            "pytest",
            "Jest",
            "Git",
            "REST API design",
            "CI/CD",
            "Agile/Scrum",
            "Postman",
        ],
    },
    "experience": [
        {
            "title": "Senior Software Engineer",
            "company": "SavannaPay (fictional digital payments company)",
            "location": "Nairobi, Kenya",
            "dates": "Mar 2023 - Present",
            "bullets": [
                "Led design and delivery of Flask and PostgreSQL REST APIs for merchant payments, processing over 20,000 daily transactions.",
                "Built React and TypeScript dashboards for reconciliation and reporting, cutting manual reconciliation time by 40%.",
                "Introduced Docker-based CI/CD with GitHub Actions and AWS deployments, reducing release time from hours to under 15 minutes.",
                "Mentored 4 junior engineers, led code reviews and improved test coverage with pytest.",
            ],
        },
        {
            "title": "Software Engineer",
            "company": "KilimoTech Solutions (fictional agritech startup)",
            "location": "Nairobi, Kenya",
            "dates": "Jan 2021 - Feb 2023",
            "bullets": [
                "Developed Django and PostgreSQL services for farmer registration, produce listings and SMS notifications serving 15,000+ smallholder farmers.",
                "Designed REST APIs consumed by a React web app and mobile clients, and documented them with OpenAPI.",
                "Optimized slow PostgreSQL queries and added indexes, reducing dashboard load times by 55%.",
                "Wrote unit and integration tests with pytest and Jest, and supported production releases on Linux and AWS.",
            ],
        },
        {
            "title": "Junior Software Developer",
            "company": "Mwangaza Digital (fictional web agency)",
            "location": "Nairobi, Kenya",
            "dates": "Jun 2019 - Dec 2020",
            "bullets": [
                "Built responsive websites and internal tools with Python/Flask, JavaScript, HTML and CSS for SME clients.",
                "Implemented form validation, authentication and reporting features, and fixed bugs reported by QA and clients.",
                "Used Git for version control and participated in Agile sprint planning and daily stand-ups.",
            ],
        },
    ],
    "education": [
        {
            "degree": "Bachelor of Science in Computer Science",
            "institution": "University of Nairobi",
            "location": "Nairobi, Kenya",
            "dates": "2015 - 2019",
            "details": "Second Class Honours (Upper Division)",
        }
    ],
    "certifications": [
        "AWS Certified Cloud Practitioner (Amazon Web Services, 2022)",
        "Scrum Fundamentals Certified (SCRUMstudy, 2020)",
        "Meta Back-End Developer Professional Certificate (Coursera, 2021)",
    ],
}


def profile_as_json(indent=2):
    """Return the fictional profile serialized for the LLM prompt."""
    return json.dumps(CANDIDATE_PROFILE, indent=indent, ensure_ascii=False)


def profile_as_text():
    """Human-readable plain-text rendering of the fictional profile."""
    p = CANDIDATE_PROFILE
    lines = [
        f"{p['full_name']} - {p['headline']}",
        f"{p['location']} | {p['email']} | {p['phone']} | {p['linkedin']} | {p['github']}",
        "",
        "SUMMARY",
        p["summary"],
        "",
        "SKILLS",
    ]
    for category, skills in p["skills"].items():
        lines.append(f"- {category}: {', '.join(skills)}")
    lines.extend(["", "EXPERIENCE"])
    for exp in p["experience"]:
        lines.append(f"{exp['title']} | {exp['company']} | {exp['location']} | {exp['dates']}")
        for bullet in exp["bullets"]:
            lines.append(f"  - {bullet}")
    lines.extend(["", "EDUCATION"])
    for edu in p["education"]:
        lines.append(
            f"{edu['degree']} | {edu['institution']} | {edu.get('location', '')} | {edu['dates']}"
        )
        if edu.get("details"):
            lines.append(f"  {edu['details']}")
    lines.extend(["", "CERTIFICATIONS"])
    for cert in p["certifications"]:
        lines.append(f"- {cert}")
    return "\n".join(lines)
